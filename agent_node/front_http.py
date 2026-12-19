# -*- coding: utf-8 -*-
"""agent node front 的 HTTP 层（批次 NODE-SPLIT）：路由/认证/代理/SSE 行泵。

对 hub 的面与旧单进程 node 逐字节一致（路径/方法/状态码/SSE 帧）；
差异全在进程边界内：本层无会话态，转发给 worker（worker_main），
worker 失联按旧语义映射 404/409/410。纯标准库。
"""
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from acp_session import PROTOCOL_VERSION, discoverModels, listKimiSessions
from model_probe import (MAX_QUEUE_MODELS, PROBE_TIMEOUT_SEC,
                         PROBE_TIMEOUT_MIN_SEC, PROBE_TIMEOUT_MAX_SEC)
from node_platform import cwdRoots, defaultCwd, nodeOs, nodeShells

_MANAGER = None
_PROBER = None
_TOKEN = ''
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class CreateHandle:
    """建会话的返回形状（与旧 AcpSession 的 sid/kimi_session_id/attachSeq 同构），
    front 的 create() 产出、HTTP 层序列化。

    pendingResults：换手时从旧 sid 捡回的结果记录（提交面下沉的补救通道，
    见 node_front._takePendingResults）；没有就是空列表。
    """

    def __init__(self, sid, kimi_session_id, attachSeq, replayCount,
                 pendingResults=None):
        self.sid = sid
        self.kimi_session_id = kimi_session_id
        self.attachSeq = attachSeq
        self.replayCount = replayCount
        self.pendingResults = pendingResults or []


def bind(manager, token, prober=None):
    """node_front.run() 装配时调用（替代旧 node_api.init）。"""
    global _MANAGER, _PROBER, _TOKEN
    _MANAGER = manager
    _PROBER = prober
    _TOKEN = token


def _liveEntry(key):
    """MCP URL 键 → 当前活条目（含 mcpToken）；找不到退回原条目/None。

    键是首任 worker 的 sid，换 worker（fork/返工/回收后重开）不换键——
    kimi 的 session/load 只在 MCP URL 与建会话一致时保留工具（反馈
    2fe63903 实测：换 URL 即丢 submit_result）。键对应的 worker 死了
    就按 mcpKey 找活着的那个（front 重启后条目全是 husk，靠这个接上）。
    """
    entry = _MANAGER.get(key)
    if entry is None:
        return _pendingEntry(key)
    if entry and not entry.get('archived'):
        return entry
    for s in _MANAGER.list():
        if s.get('mcpKey') == key and not s.get('archived'):
            return s
    return entry


def _pendingEntry(key):
    """front 尚未登记、worker 已启动时的 MCP 入口（反馈 54a64712）。

    kimi 在 session/new 时立即初始化 MCP，而 front 要等 waitWorkerReady
    返回后才写注册表——这几毫秒里 /mcp 会 404，kimi 永久记 mcp.server_failed。
    .port 与 spec 由 worker 在启动 kimi 前写好，从这里取每会话令牌并放行。
    """
    pool = getattr(_MANAGER, 'pool', None)
    spec = pool.pendingSpec(key) if pool is not None else None
    if not spec:
        return None
    token = ''
    for entry in spec.get('mcpServers') or []:
        if not isinstance(entry, dict) or entry.get('name') != 'deskport':
            continue
        for header in entry.get('headers') or []:
            if header.get('name') == 'X-Deskport-Session-Token':
                token = header.get('value') or ''
    return {'sid': key, 'archived': False, 'mcpToken': token, 'starting': True}


def _liveSid(key):
    return (_liveEntry(key) or {}).get('sid') or key


class Handler(BaseHTTPRequestHandler):
    server_version = 'DeskportAgentNode/1.0'

    def log_message(self, fmt, *args):
        sys.stdout.write('[%s] %s\n' % (time.strftime('%m-%d %H:%M:%S'),
                                        fmt % args))

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        if not _TOKEN:
            return True
        got = self.headers.get('X-Agent-Token') or ''
        return hmac.compare_digest(got, _TOKEN)

    def _body(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if length > 2 * 1024 * 1024:
                return None
            return json.loads(self.rfile.read(length).decode('utf-8')) if length else {}
        except (ValueError, UnicodeDecodeError):
            return None

    def _sid(self):
        parts = urlparse(self.path).path.split('/')
        return parts[3] if len(parts) > 3 else ''

    def _querySince(self):
        qs = parse_qs(urlparse(self.path).query)
        try:
            return int((qs.get('since') or ['0'])[0])
        except ValueError:
            return 0

    # ---- 代理 ----

    def _proxy(self, sid, method, suffix, body=None, timeout=60, entry=None):
        """转发到 worker；返回 (status, payload)。

        进程级故障按旧语义映射：sid 不存在 404；已归档 husk 409；
        worker 已死 410（hub 的 prompt 路径据此让任务转 paused 再 resume）。
        """
        entry = entry if entry is not None else _MANAGER.get(sid)
        if not entry:
            return 404, {'error': '会话不存在'}
        if entry.get('archived'):
            return 409, {'error': '会话已归档，请用 sessionId 新建并 resume'}
        try:
            return _MANAGER.workerRequest(sid, method, suffix, body, timeout)
        except Exception:
            _MANAGER.markDead(sid)
            return 410, {'error': '进程已回收，请用 sessionId 重新接续'}

    def _proxyStream(self, sid, suffix):
        """SSE 行泵：worker 的帧原样穿给 hub（含心跳与终止帧）。

        worker 侧流结束（会话死亡推完）时补发同样的 event: end，保证 hub 的
        _streamLoop 看到会话终结、任务转 paused——与旧单进程行为一致。
        """
        entry = _MANAGER.get(sid)
        if not entry:
            return self._json(404, {'error': '会话不存在'})
        if entry.get('archived'):
            return self._json(409, {'error': '会话已归档，请用 sessionId 新建并 resume'})
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        upstreamEnded = False
        try:
            while True:
                info = _MANAGER.readPort(sid)
                if not info or not info.get('port'):
                    # worker 已 clean exit（port 文件被清）→ 标记死亡后终止
                    _MANAGER.markDead(sid)
                    break
                url = 'http://127.0.0.1:%d%s' % (int(info['port']), suffix)
                req = urllib.request.Request(url)
                if info.get('httpToken'):
                    req.add_header('X-Worker-Token', info['httpToken'])
                try:
                    with _OPENER.open(req, timeout=300) as resp:
                        for raw in resp:
                            line = raw.decode('utf-8', 'replace')
                            self.wfile.write(line.encode('utf-8'))
                            self.wfile.flush()
                            if line.startswith('event:'):
                                upstreamEnded = True
                except Exception:
                    # 瞬断重开；确已死亡（探活不通）才标记并终止
                    if not _MANAGER.workerAlive(sid):
                        _MANAGER.markDead(sid)
                        break
                if upstreamEnded:
                    return
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        try:
            self.wfile.write(b'event: end\n\n')
            self.wfile.flush()
        except OSError:
            pass

    # ---- 路由 ----

    def do_GET(self):
        path = urlparse(self.path).path
        if path == '/health':
            sessions = _MANAGER.list()
            alive = sum(1 for s in sessions if isinstance(s.get('dead'), bool)
                        and not s['dead'])
            models = discoverModels()
            modelStatus = _PROBER.status(models['models']) if _PROBER else {}
            modelStatus = {m: v for m, v in modelStatus.items()
                           if v['usable'] is not None}
            usable = sorted(m for m, v in modelStatus.items() if v['usable'] is True)
            return self._json(200, {'ok': True, 'service': 'deskport-agent-node',
                                    'protocolVersion': PROTOCOL_VERSION,
                                    'sessions': len(sessions), 'alive': alive,
                                    'uptime': _MANAGER.uptime(),
                                    'models': models['models'],
                                    'defaultModel': models['default'],
                                    'modelEfforts': models.get('efforts') or {},
                                    'os': nodeOs(), 'shells': nodeShells(),
                                    'defaultCwd': defaultCwd(), 'cwdRoots': cwdRoots(),
                                    'modelStatus': modelStatus,
                                    'usableModels': usable,
                                    'workers': _MANAGER.workersSummary()})
        if not self._authed():
            return self._json(401, {'error': '认证失败'})
        if path == '/api/kimi-sessions':
            qs = parse_qs(urlparse(self.path).query)
            cwd = (qs.get('cwd') or [''])[0].strip()
            try:
                limit = int((qs.get('limit') or ['30'])[0])
            except ValueError:
                limit = 30
            try:
                sessions = listKimiSessions(_MANAGER.kimi_bin,
                                            cwd=cwd or None, limit=limit)
            except RuntimeError as e:
                return self._json(502, {'error': str(e)})
            except subprocess.TimeoutExpired:
                return self._json(502, {'error': 'session list 超时'})
            return self._json(200, {'sessions': sessions})
        if path == '/api/sessions':
            return self._json(200, {'sessions': _MANAGER.list()})
        if path.startswith('/api/sessions/'):
            sid = self._sid()
            entry = _MANAGER.get(sid)
            if not entry:
                return self._json(404, {'error': '会话不存在'})
            if path.endswith('/events'):
                status, payload = self._proxy(
                    sid, 'GET', '/events?since=%d' % self._querySince())
                return self._json(status, payload)
            if path.endswith('/events/stream'):
                return self._proxyStream(sid, '/events/stream?since=%d'
                                         % self._querySince())
            if entry.get('archived'):
                return self._json(409, {'error': '会话已归档，请用 sessionId 新建并 resume'})
            status, payload = self._proxy(sid, 'GET', '/meta')
            return self._json(status, payload)
        return self._json(404, {'error': 'not found'})

    def do_POST(self):
        if not self._authed():
            return self._json(401, {'error': '认证失败'})
        path = urlparse(self.path).path
        data = self._body()
        if data is None:
            return self._json(400, {'error': '请求体不是合法 JSON'})
        if path == '/api/sessions':
            cwd = str(data.get('cwd') or '').strip() or os.path.expanduser('~')
            mode = str(data.get('mode') or 'auto').strip()
            title = str(data.get('title') or '').strip()
            model = str(data.get('model') or '').strip()
            effort = str(data.get('effort') or '').strip()
            resume = str(data.get('sessionId') or '').strip() or None
            kimiSessionId = str(data.get('kimiSessionId') or '').strip()
            # 默认 fork 只用于首次接手 kimiSessionId；只带 sessionId 的
            # resume/自动接续默认 load 当前会话，不复制（除非显式传 fork）
            forkRaw = data.get('fork')
            if forkRaw is None:
                fork = bool(kimiSessionId) and not resume
            else:
                fork = forkRaw is not False and str(forkRaw).lower() != 'false'
            try:
                handle = _MANAGER.create(cwd, mode, title, resume, model,
                                         kimi_session_id=kimiSessionId,
                                         fork=fork, effort=effort,
                                         expects=data.get('expects') or '',
                                         mcp_servers=data.get('mcpServers') or [])
            except RuntimeError as e:
                return self._json(400, {'error': str(e)})
            except Exception as e:
                return self._json(502, {'error': 'ACP 启动失败: %s' % e})
            return self._json(200, {'sid': handle.sid,
                                    'kimiSessionId': handle.kimi_session_id,
                                    'attachSeq': handle.attachSeq,
                                    'replayCount': handle.replayCount,
                                    'pendingResults': handle.pendingResults})
        if path == '/api/probe-models':
            models = data.get('models')
            if models is not None and (
                    not isinstance(models, list) or len(models) > MAX_QUEUE_MODELS
                    or any(not isinstance(m, str) for m in models)):
                return self._json(400, {'error': 'models 必须是字符串数组'
                                                 '且不超过 %d 项' % MAX_QUEUE_MODELS})
            try:
                timeout = max(PROBE_TIMEOUT_MIN_SEC,
                              min(int(data.get('timeout') or PROBE_TIMEOUT_SEC),
                                  PROBE_TIMEOUT_MAX_SEC))
            except (TypeError, ValueError):
                timeout = PROBE_TIMEOUT_SEC
            target = [m.strip() for m in models or discoverModels()['models']]
            if _PROBER is None:
                return self._json(503, {'error': '探测组件未初始化'})
            queuedModels = _PROBER.probe(target, force=True, timeout=timeout)
            return self._json(200, {'queued': len(queuedModels),
                                    'models': queuedModels,
                                    'timeoutSec': timeout})
        sid = self._sid()
        if path.endswith('/mcp'):
            # 提交面（下沉）：执行方的 submit_result 落在本机 front，再代理到
            # 该会话的 worker。认证同其它端点（X-Agent-Token = front 令牌），
            # 新会话还须 X-Deskport-Session-Token 与条目 mcpToken 相符——
            # 共享令牌不能代别的会话提交（反馈 415ffdb8②）。存量会话无
            # mcpToken，走兼容并记 WARN（硬切会打断活跃任务的 submit_result）。
            entry = _liveEntry(sid)
            expected = (entry or {}).get('mcpToken') or ''
            if expected:
                got = self.headers.get('X-Deskport-Session-Token') or ''
                if not hmac.compare_digest(got, expected):
                    return self._json(403, {'error': '会话提交凭证无效'})
            elif entry:
                sys.stdout.write('[mcp] WARN legacy session %s shared-token-only\n'
                                 % sid)
            status, payload = self._proxy((entry or {}).get('sid') or sid,
                                          'POST', '/mcp', data, entry=entry)
            return self._json(status, payload)
        if path.endswith('/prompt'):
            status, payload = self._proxy(sid, 'POST', '/prompt', data)
            return self._json(status, payload)
        if path.endswith('/permission'):
            status, payload = self._proxy(sid, 'POST', '/permission', data)
            return self._json(status, payload)
        if path.endswith('/cancel'):
            status, payload = self._proxy(sid, 'POST', '/cancel', data)
            return self._json(status, payload)
        if path.endswith('/mode'):
            status, payload = self._proxy(sid, 'POST', '/mode', data)
            return self._json(status, payload)
        return self._json(404, {'error': 'not found'})

    def do_DELETE(self):
        if not self._authed():
            return self._json(401, {'error': '认证失败'})
        if urlparse(self.path).path.startswith('/api/sessions/'):
            ok = _MANAGER.deleteByAny(self._sid())
            return self._json(200 if ok else 404, {'ok': ok})
        return self._json(404, {'error': 'not found'})
