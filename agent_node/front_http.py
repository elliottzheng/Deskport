# -*- coding: utf-8 -*-
"""agent node front HTTP 层：路由/认证/worker 代理/SSE 行泵与单发 exec。"""
import hmac
import json
import os
import signal
import subprocess
import threading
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
MAX_EXEC_OUTPUT = 2 * 1024 * 1024
CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0

def _exec(data):
    raw, timeout = data.get('command'), data.get('timeoutSec', 30)
    if not isinstance(raw, str) or not raw.strip():
        return 400, {'error': 'command 必须是非空字符串'}
    if '\x00' in raw:
        return 400, {'error': 'command 含 NUL 字符'}
    cwd = str(data.get('cwd') or '').strip() or defaultCwd()
    if len(cwd) > 500 or '\x00' in cwd:
        return 400, {'error': 'cwd 过长或含 NUL 字符'}
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 600:
        return 400, {'error': 'timeoutSec 必须是 1–600 的整数'}
    cwd = os.path.expanduser(cwd)
    if not os.path.isdir(cwd):
        return 400, {'error': 'cwd 不存在或不是目录'}
    def pump(pipe, buf):
        with pipe:
            while True:
                chunk = pipe.read1(65536)
                if not chunk:
                    break
                buf.extend(chunk[:max(0, MAX_EXEC_OUTPUT - len(buf))])
    def kill(proc):
        if os.name == 'nt':
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10,
                           creationflags=CREATE_NO_WINDOW)
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            raw if os.name == 'nt' else ['/bin/sh', '-c', raw], shell=os.name == 'nt',
            cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=os.name != 'nt',
            creationflags=(CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                           if os.name == 'nt' else 0))
    except OSError as exc:
        return 500, {'error': '执行失败: %s' % exc}
    out, errOut = bytearray(), bytearray()
    threads = [threading.Thread(target=pump, args=(p, b), daemon=True)
               for p, b in ((proc.stdout, out), (proc.stderr, errOut))]
    for thread in threads:
        thread.start()
    timedOut = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timedOut = True
        try:
            kill(proc)
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass
    for thread in threads:
        thread.join(timeout=3)
    return 200, dict(exit=None if timedOut else proc.returncode, timedOut=timedOut,
                     reason='timeout' if timedOut else '', out=bytes(out).decode('utf-8', 'replace'),
                     err=bytes(errOut).decode('utf-8', 'replace'), outTruncated=len(out) >= MAX_EXEC_OUTPUT,
                     errTruncated=len(errOut) >= MAX_EXEC_OUTPUT, durationMs=int((time.monotonic() - started) * 1000), timeoutSec=timeout, pid=proc.pid)


class CreateHandle:
    """建会话的返回形状；pendingResults 为换手时捡回的结果记录。"""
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
    """MCP URL 键对应的活条目；找不到时退回原条目或 pending 条目。"""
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
    """front 未登记、worker 已启动时，从 pending spec 取会话令牌并放行。"""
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
        """转发到 worker；进程故障按旧语义映射 404/409/410。"""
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
        """SSE 行泵：worker 帧原样推送，进程死亡时补 event: end。"""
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
        if path == '/api/exec':
            status, payload = _exec(data)
            return self._json(status, payload)
        if path == '/api/sessions':
            cwd = str(data.get('cwd') or '').strip() or os.path.expanduser('~')
            mode = str(data.get('mode') or 'auto').strip()
            title = str(data.get('title') or '').strip()
            model = str(data.get('model') or '').strip()
            effort = str(data.get('effort') or '').strip()
            resume = str(data.get('sessionId') or '').strip() or None
            kimiSessionId = str(data.get('kimiSessionId') or '').strip()
            # 仅首次接手默认 fork；resume 默认 load 当前会话。
            forkRaw = data.get('fork')
            if forkRaw is None:
                fork = bool(kimiSessionId) and not resume
            else:
                fork = forkRaw is not False and str(forkRaw).lower() != 'false'
            engine = str(data.get('engine') or '').strip().lower() or None
            if engine is not None and engine not in ('kimi', 'codex'):
                return self._json(400, {'error': '不支持的 engine: %s' % engine})
            try:
                handle = _MANAGER.create(cwd, mode, title, resume, model,
                                         kimi_session_id=kimiSessionId,
                                         fork=fork, effort=effort,
                                         expects=data.get('expects') or '',
                                         engine=engine,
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
            # 提交面下沉：新会话须匹配每会话令牌，存量会话兼容共享令牌。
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
