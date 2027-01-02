# -*- coding: utf-8 -*-
"""agent node worker（批次 NODE-SPLIT）：一会话一进程，持有 kimi acp 子进程。

front 按需 detached 拉起本进程（见 node_front._spawnWorker）；本进程绑定
127.0.0.1 随机端口并以 <data>/workers/<sid>.port 对外报点，就绪协议走 /ready
（含 kimi spawn/initialize/session/load 全程结果）。

职责边界（设计稿 §3）：kimi 管道、turn queue、ring、权限闸门归 worker；
HTTP 面/认证/注册表归 front。会话端点语义与旧单进程 node 逐字一致。
纯标准库；本地/远程/联邦成员同一份代码（节点等价原则）。

提交面（2026-11-30 下沉）：/mcp 端点把执行方的 submit_result 收在本机，
协议与 schema 在 mcp_submit.py——kimi 不再指向 hub 地址（节点→hub 跨网
不可达时 MCP 静默丢失，工具清单里直接没有 submit_result），结果经会话
ring + hub 已开着的 SSE 流回流。
"""
import hmac
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from acp_session import AcpSession, IDLE_KILL_SECONDS, nowMs, \
    forkKimiSession, kimiSessionWorkDir
try:
    from codex_session import CodexSession
except ModuleNotFoundError:
    from agent_node.codex_session import CodexSession
from mcp_submit import handleCall as mcpHandleCall

CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


def _codeStamp():
    import hashlib
    try:
        with open(os.path.abspath(__file__), 'rb') as f:
            return hashlib.sha1(f.read()).hexdigest()[:12]
    except OSError:
        return ''


class _State:
    """就绪态 + 停机请求。"""

    def __init__(self):
        self.ready = False
        self.failed = False
        self.kind = ''          # fork / load-timeout / in-use / acp：失败归类
        self.phase = ''         # workdir / fork / load / ready
        self.forkedSessionId = ''
        self.error = ''
        self.stderrTail = ''
        self.stopAsked = False


def _forkRecordPath(data_dir, sid):
    return os.path.join(data_dir, 'workers', sid + '.fork.json')


def _writeForkRecord(data_dir, sid, source, forked):
    if not data_dir or not sid or not forked:
        return
    try:
        os.makedirs(os.path.join(data_dir, 'workers'), exist_ok=True)
        with open(_forkRecordPath(data_dir, sid), 'w', encoding='utf-8') as f:
            json.dump({'source': source, 'forkedSessionId': forked}, f)
    except OSError:
        pass


def _startFailureKind(msg):
    low = msg.lower()
    if 'session/load' in msg and ('超时' in msg or 'timeout' in low):
        return 'load-timeout'
    if 'in use' in low or '占用' in msg:
        return 'in-use'
    return 'acp'


def _adopt(session, spec, kimi_bin, state, data_dir='', sid=''):
    """接管/新建会话（旧 SessionManager.create 的同款序列，搬到 worker）。

    顺序与旧实现一致：workDir 查询 →（fork 或直接接管）→ session/load；
    fork 失败归类 kind=fork（front 映射 400 原文透传），session/load 超时
    归类 kind=load-timeout、占用归类 kind=in-use，其余 acp（502）。
    fork 成功后写 <sid>.fork.json，供 front 在失败/超时时登记残留副本。
    """
    try:
        resume_id = None
        kid = str(spec.get('kimiSessionId') or '').strip()
        if getattr(session, 'engine', '') == 'codex':
            # Codex：thread/resume 直接接管，不做 kimi workDir/fork
            state.phase = 'load'
            session.start(kid or None, spec.get('mcpServers') or [])
            state.phase = 'ready'
            state.ready = True
            return
        if kid:
            state.phase = 'workdir'
            try:
                work_dir = kimiSessionWorkDir(kimi_bin, kid)
            except Exception:
                work_dir = ''
            if work_dir:
                session.cwd = work_dir
            if spec.get('fork'):
                state.phase = 'fork'
                try:
                    resume_id = forkKimiSession(kimi_bin, kid, session.cwd)
                except (RuntimeError, subprocess.TimeoutExpired) as e:
                    state.failed = True
                    state.kind = 'fork'
                    state.error = str(e)
                    state.stderrTail = '\n'.join(session.stderr_lines[-8:])
                    return
                state.forkedSessionId = resume_id
                _writeForkRecord(data_dir, sid, kid, resume_id)
            else:
                resume_id = kid
        state.phase = 'load'
        session.start(resume_id, spec.get('mcpServers') or [])
        state.phase = 'ready'
        state.ready = True
    except Exception as e:
        msg = str(e)
        state.failed = True
        state.kind = _startFailureKind(msg)
        state.error = msg[:300]
        state.stderrTail = '\n'.join(session.stderr_lines[-8:])


def _makeHandler(session, state, data_dir, sid, expects='', http_token=''):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'DeskportAgentNodeWorker/1.0'

        def log_message(self, fmt, *args):
            sys.stdout.write('[worker %s] %s\n' % (sid[:8], fmt % args))

        def _authed(self):
            return not http_token or hmac.compare_digest(
                self.headers.get('X-Worker-Token') or '', http_token)

        def _mcp(self, body):
            """提交面（下沉）：执行方的 submit_result 收在本机，协议与
            schema 在 mcp_submit.handleCall——结果写 ring 经 SSE 回流 hub，
            并落一份 result.json 供 front 换手捡回。"""
            return mcpHandleCall(body, expects, sid, session, data_dir)

        def _json(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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

        def do_GET(self):
            if not self._authed():
                return self._json(401, {'error': '认证失败'})
            path = urlparse(self.path).path
            if path == '/health':
                return self._json(200, {'ok': True, 'sid': sid,
                                        'dead': session.dead})
            if path == '/ready':
                extra = {'phase': state.phase,
                         'forkedSessionId': state.forkedSessionId}
                if state.failed:
                    return self._json(200, {'ready': False, 'failed': True,
                                            'kind': state.kind,
                                            'error': state.error,
                                            'stderrTail': state.stderrTail,
                                            **extra})
                if state.ready:
                    return self._json(200, {
                        'ready': True,
                        'kimiSessionId': session.kimi_session_id,
                        'attachSeq': session.ring.seq(),
                        'replayCount': session.replayCount, **extra})
                return self._json(200, {'ready': False, **extra})
            if path == '/meta':
                meta = session.meta()
                meta['attachSeq'] = session.ring.seq()
                meta['replayCount'] = session.replayCount
                return self._json(200, meta)
            if path == '/events':
                ring = session.ring
                return self._json(200, {'events': ring.since(self._querySince()),
                                        'seq': ring.seq(),
                                        'running': session.running,
                                        'dead': session.dead})
            if path == '/events/stream':
                return self._streamEvents()
            return self._json(404, {'error': 'not found'})

        def _streamEvents(self):
            """与旧单进程 node 的 SSE 逐字一致：data 帧 + 25s 心跳 + 终止帧。"""
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            since = self._querySince()
            ring = session.ring
            try:
                while True:
                    events, latest = ring.waitSince(since, timeout=25)
                    for event in events:
                        since = max(since, event.get('seq', 0))
                        self.wfile.write(('data: %s\n\n' % json.dumps(
                            event, ensure_ascii=False)).encode('utf-8'))
                    if session.dead and latest == since:
                        self.wfile.write(b'event: end\n\n')
                        self.wfile.flush()
                        return
                    self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_POST(self):
            if not self._authed():
                return self._json(401, {'error': '认证失败'})
            path = urlparse(self.path).path
            data = self._body()
            if data is None:
                return self._json(400, {'error': '请求体不是合法 JSON'})
            if path == '/shutdown':
                state.stopAsked = True
                threading.Thread(target=_cleanExit, args=(session, data_dir, sid),
                                 daemon=True).start()
                return self._json(200, {'ok': True})
            if path.endswith('/mcp'):
                return self._json(*self._mcp(data))
            if path.endswith('/prompt'):
                if session.dead:
                    return self._json(410, {'error': '进程已回收，请用 sessionId 重新接续'})
                text = str(data.get('text') or '').strip()
                if not text:
                    return self._json(400, {'error': 'text 不能为空'})
                accepted = session.enqueuePrompt(text)
                if accepted is None:
                    return self._json(409, {'error': '会话正在执行，请稍候'})
                return self._json(202, {'accepted': True})
            if path.endswith('/permission'):
                requestId = str(data.get('requestId') or '')
                optionId = str(data.get('optionId') or '')
                try:
                    # kimi requestId 是整数；codex server 请求 id 可能是字符串，
                    # 不能 int() 强转（会 400 死锁审批）
                    acpReqId = int(requestId) if requestId.lstrip('-').isdigit() \
                        else requestId
                except ValueError:
                    return self._json(400, {'error': 'requestId 不合法'})
                ok = session.submitDecision(acpReqId, optionId)
                return self._json(200 if ok else 404, {'ok': ok})
            if path.endswith('/cancel'):
                session.cancelTurn()
                return self._json(200, {'ok': True})
            if path.endswith('/mode'):
                mode = str(data.get('mode') or '').strip()
                if not mode:
                    return self._json(400, {'error': 'mode 不能为空'})
                try:
                    session.setMode(mode)
                except RuntimeError as e:
                    return self._json(502, {'error': str(e)})
                return self._json(200, {'ok': True, 'mode': mode})
            return self._json(404, {'error': 'not found'})

    return Handler


def _cleanExit(session, data_dir, sid):
    """clean shutdown：停 kimi、清 port/spec 文件、退进程。

    与旧 reapIdle/stop 语义一致（硬终止 + 释放挂起审批）；停车回收协议
    （设计稿 §7.1）杀的就是这个进程，会话上下文由 kimi 持久化保留。
    """
    time.sleep(0.05)
    try:
        session.stop()
    except Exception:
        pass
    wdir = os.path.join(data_dir, 'workers')
    for suffix in ('.port', '.spec.json'):
        try:
            os.remove(os.path.join(wdir, sid + suffix))
        except OSError:
            pass
    os._exit(0)


def run(sid, spec_path, kimi_bin, data_dir):
    with open(spec_path, 'r', encoding='utf-8') as f:
        spec = json.load(f)
    engine = str(spec.get('engine') or 'kimi').strip().lower()
    if engine not in ('kimi', 'codex'):
        raise RuntimeError('不支持的 engine: %s' % engine)
    session_cls = CodexSession if engine == 'codex' else AcpSession
    # codex 二进制只认运维环境变量/默认名，HTTP/spec 不得指定任意二进制
    engine_bin = (str(os.environ.get('CODEX_BIN') or 'codex')
                  if engine == 'codex' else kimi_bin)
    session = session_cls(sid, str(spec.get('cwd') or os.path.expanduser('~')),
                         str(spec.get('mode') or 'auto'), engine_bin,
                         str(spec.get('title') or ''), str(spec.get('model') or ''),
                         str(spec.get('effort') or ''))
    state = _State()
    server = ThreadingHTTPServer(('127.0.0.1', 0), _makeHandler(
        session, state, data_dir, sid, str(spec.get('expects') or ''),
        str(spec.get('httpToken') or '')))
    server.daemon_threads = True
    port = server.server_address[1]
    wdir = os.path.join(data_dir, 'workers')
    os.makedirs(wdir, exist_ok=True)
    with open(os.path.join(wdir, sid + '.port'), 'w', encoding='utf-8') as f:
        json.dump({'port': port, 'pid': os.getpid(),
                   'codeStamp': _codeStamp(), 'startedAt': nowMs(),
                   'httpToken': spec.get('httpToken') or ''}, f)

    threading.Thread(target=_adopt,
                     args=(session, spec, kimi_bin, state, data_dir, sid),
                     daemon=True).start()

    def _onTerm(signum, frame):
        _cleanExit(session, data_dir, sid)
    signal.signal(signal.SIGTERM, _onTerm)
    signal.signal(signal.SIGINT, _onTerm)

    def _idleReap():
        """空闲自退（替代旧 reapIdle，语义不变）：超时未活动的会话自行退出。"""
        while True:
            time.sleep(30)
            if state.stopAsked or session.dead:
                return
            if not session.running \
                    and nowMs() - session.last_active > IDLE_KILL_SECONDS * 1000:
                _cleanExit(session, data_dir, sid)
                return
    threading.Thread(target=_idleReap, daemon=True).start()

    print('[worker %s] listening on 127.0.0.1:%d cwd=%s kimi=%s'
          % (sid[:8], port, session.cwd, kimi_bin), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    _cleanExit(session, data_dir, sid)
