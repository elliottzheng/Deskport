# -*- coding: utf-8 -*-
"""批次 NODE-SPLIT：front HTTP 面（front_http.py）的路由/认证/代理映射。

从 test_node_split.py 拆出（文件预算 ≤400）；worker 采用序列与注册表
语义留在 test_node_split.py。用桩 manager 起真 HTTP 服务打真请求。
"""
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'agent_node')


@pytest.fixture(autouse=True)
def _nodePath():
    """测试期间把 agent_node/ 挂上 sys.path，用完即还——
    模块级 insert 会把同进程里其它测试的 `import agent_node`（包导入）
    污染成模块导入（目录里恰好有 agent_node.py），实测把
    test_agent_node_cli 的包导入打挂。
    """
    sys.path.insert(0, NODE_DIR)
    yield
    try:
        sys.path.remove(NODE_DIR)
    except ValueError:
        pass


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- C. front HTTP 面

class _StubManager:
    def __init__(self):
        self.created = None
        self.deleted = None
        self.kimi_bin = 'kimi'
    def create(self, cwd, mode, title, resume, model, kimi_session_id='',
               fork=True, mcp_servers=None, effort='', expects=''):
        self.created = {'cwd': cwd, 'mode': mode, 'sessionId': resume,
                        'kimiSessionId': kimi_session_id, 'fork': fork,
                        'mcpServers': mcp_servers, 'expects': expects}
        return SimpleNamespace(sid='s-http', kimi_session_id='session_x',
                               attachSeq=1, replayCount=0, pendingResults=[])
    def list(self):
        return [{'sid': 's-http', 'mode': 'plan', 'dead': False, 'createdAt': 1}]
    def get(self, sid):
        if sid == 's-http':
            return {'sid': sid, 'archived': False}
        return None
    def deleteByAny(self, sid):
        self.deleted = sid
        return True
    def markDead(self, sid):
        pass
    def uptime(self):
        return 1234
    def readPort(self, sid):
        return None
    def workerAlive(self, sid):
        return None
    def pruneLoop(self):
        pass
    def adoptLiveWorkers(self):
        return 0
    def workerRequest(self, sid, method, suffix, body=None, timeout=30):
        if suffix.startswith('/prompt'):
            return 202, {'accepted': True}
        return 200, {'ok': True}
    def workersSummary(self):
        return {'total': 0, 'alive': 0, 'codeStamps': {}}


@pytest.fixture
def frontHttp(tmp_path, monkeypatch):
    import front_http
    stub = _StubManager()
    front_http.bind(stub, 'tok-http', None)
    server = None
    def _start():
        nonlocal server
        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(('127.0.0.1', 0), front_http.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_address[1]
    port = _start()
    yield SimpleNamespace(stub=stub, port=port)
    server.shutdown()


def _req(port, method, path, body=None, token='tok-http', extra=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), data=data,
                               method=method)
    r.add_header('X-Agent-Token', token)
    for k, v in (extra or {}).items():
        r.add_header(k, v)
    if data:
        r.add_header('Content-Type', 'application/json')
    try:
        with _opener.open(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


@pytest.fixture
def modeApi(tmp_path, monkeypatch):
    from flask import Flask
    from modules import tasks_api, tasks_store as store
    from modules.tasks_store import TaskRepository
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    repo.load()
    monkeypatch.setattr(store, 'repo', repo)
    app = Flask(__name__)
    app.register_blueprint(tasks_api.blueprint)
    task = {'id': 'mode-1', 'status': 'waiting', 'mode': 'default', 'seq': 0, 'events': []}
    repo.put(task)
    return SimpleNamespace(client=app.test_client(), repo=repo, task=task)


def _setMode(api, mode):
    return api.client.post('/api/tasks/mode-1/mode', json={'mode': mode})


def test_task_mode_calls_remote_client_before_persisting(modeApi, monkeypatch):
    from modules.agent_nodes import RemoteAcpClient
    client = RemoteAcpClient(cwd='/tmp', node='ai-xmyz')
    calls = []
    monkeypatch.setattr(client, 'set_mode',
                        lambda mode: calls.append((mode, modeApi.task['mode'])))
    modeApi.repo.setAgent('mode-1', {'client': client})
    assert _setMode(modeApi, 'plan').status_code == 200
    assert calls == [('plan', 'default')]
    assert modeApi.task['mode'] == 'plan'
    assert modeApi.task['events'][-1]['text'] == '模式已切换: plan'


def test_task_mode_running_stays_409(modeApi):
    calls = []
    modeApi.repo.setAgent('mode-1', {'client': SimpleNamespace(set_mode=calls.append)})
    modeApi.task['status'] = 'running'
    beforeSeq = modeApi.task['seq']
    assert _setMode(modeApi, 'auto').status_code == 409
    assert not calls and modeApi.task['mode'] == 'default'
    assert modeApi.task['seq'] == beforeSeq


def test_task_mode_failure_keeps_mode_and_events(modeApi):
    def fail(mode):
        raise RuntimeError('remote mode failed')
    modeApi.repo.setAgent('mode-1', {'client': SimpleNamespace(set_mode=fail)})
    beforeSeq = modeApi.task['seq']
    resp = _setMode(modeApi, 'yolo')
    assert resp.status_code == 502
    assert resp.get_json()['error'] == 'remote mode failed'
    assert modeApi.task['mode'] == 'default' and modeApi.task['seq'] == beforeSeq
    assert all('模式已切换' not in e.get('text', '') for e in modeApi.task['events'])


def test_task_mode_without_client_defers(modeApi):
    assert _setMode(modeApi, 'plan').status_code == 200
    assert modeApi.task['mode'] == 'plan'
    assert modeApi.task['events'][-1]['text'] == '模式将在下次唤醒时生效: plan'


def test_front_http_create_body_reaches_registry(frontHttp):
    status, body = _req(frontHttp.port, 'POST', '/api/sessions', {
        'cwd': '/mnt/x', 'mode': 'default', 'sessionId': 'session_a',
        'kimiSessionId': 'session_a', 'fork': False, 'expects': 'impl',
        'mcpServers': [{'name': 'deskport'}]})
    assert status == 200 and body['sid'] == 's-http'
    assert frontHttp.stub.created == {'cwd': '/mnt/x', 'mode': 'default',
                                      'sessionId': 'session_a',
                                      'kimiSessionId': 'session_a', 'fork': False,
                                      'mcpServers': [{'name': 'deskport'}],
                                      'expects': 'impl'}
    # 提交面下沉（2026-11-30）：响应带 pendingResults，
    # 换手时捡回旧 worker 死前落盘的结果
    assert body['pendingResults'] == []


def test_front_http_fork_defaults(frontHttp):
    _req(frontHttp.port, 'POST', '/api/sessions', {'cwd': '/x', 'sessionId': 'cur'})
    assert frontHttp.stub.created['fork'] is False
    _req(frontHttp.port, 'POST', '/api/sessions', {'cwd': '/x', 'kimiSessionId': 'orig'})
    assert frontHttp.stub.created['fork'] is True


def test_front_http_mcp_route_proxies_to_worker(frontHttp):
    """POST /api/sessions/<sid>/mcp 代理到 worker（提交面下沉）。"""
    seen = {}
    def record(sid, method, suffix, body=None, timeout=30):
        seen.update(sid=sid, method=method, suffix=suffix, body=body)
        return 200, {'jsonrpc': '2.0', 'id': 1, 'result': {'ok': True}}
    frontHttp.stub.workerRequest = record
    status, body = _req(frontHttp.port, 'POST',
                           '/api/sessions/s-http/mcp',
                           {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    assert status == 200 and body['result'] == {'ok': True}
    assert seen == {'sid': 's-http', 'method': 'POST', 'suffix': '/mcp',
                    'body': {'jsonrpc': '2.0', 'id': 1,
                             'method': 'tools/list'}}


def test_front_http_auth_required(frontHttp):
    status, _ = _req(frontHttp.port, 'GET', '/api/sessions', token='wrong')
    assert status == 401


def test_front_http_session_routes_proxy(frontHttp):
    status, body = _req(frontHttp.port, 'GET', '/api/sessions')
    assert status == 200 and body['sessions'][0]['mode'] == 'plan'
    assert _req(frontHttp.port, 'GET', '/api/sessions/s-http')[0] == 200
    assert _req(frontHttp.port, 'GET', '/api/sessions/nope')[0] == 404
    assert _req(frontHttp.port, 'POST', '/api/sessions/s-http/prompt',
                {'text': 'hi'})[0] == 202
    assert _req(frontHttp.port, 'POST', '/api/sessions/s-http/cancel')[0] == 200
    status, _ = _req(frontHttp.port, 'DELETE', '/api/sessions/kimi-xyz')
    assert status == 200 and frontHttp.stub.deleted == 'kimi-xyz'


def test_front_http_health_self_reports_platform(frontHttp):
    import front_http
    class Prober:
        def status(self, declared=()):
            return {'m': {'usable': False, 'checkedAt': 1, 'reason': 'timeout',
                          'timeoutSec': 30, 'error': '探测超时(30s)'}}
    front_http.bind(frontHttp.stub, 'tok-http', Prober())
    status, body = _req(frontHttp.port, 'GET', '/health', token='')
    assert status == 200
    from node_platform import cwdRoots, defaultCwd, nodeOs, nodeShells
    assert body['os'] == nodeOs() and body['shells'] == nodeShells()
    assert body['defaultCwd'] == defaultCwd() and body['cwdRoots'] == cwdRoots()
    assert body['modelStatus']['m']['reason'] == 'timeout'
    assert body['workers'] == {'total': 0, 'alive': 0, 'codeStamps': {}}
    assert body['protocolVersion'] == 1


def test_front_http_kimi_sessions_endpoint(frontHttp, monkeypatch):
    """GET /api/kimi-sessions：cwd/limit 透传给列举函数（旧 node_api 同款）。"""
    import front_http
    seen = {}
    monkeypatch.setattr(front_http, 'listKimiSessions',
                        lambda bin_, cwd=None, limit=100: (
                            seen.update(cwd=cwd, limit=limit) or [{'id': 's1'}]))
    status, body = _req(frontHttp.port, 'GET',
                        '/api/kimi-sessions?cwd=/mnt/x&limit=5')
    assert status == 200 and body == {'sessions': [{'id': 's1'}]}
    assert seen == {'cwd': '/mnt/x', 'limit': 5}


def test_stub_manager_covers_registry_facade():
    """桩必须实现注册表门面的全部公开方法——接口漂移的机械防线。
    scratch 实测教训：workerRequest/readPort/workerAlive 搬进 WorkerPool
    后 front_http 调不到，单测却全绿（桩还模仿旧接口），只有真链路红。
    本条把"桩与真实门面一致"变成断言：门面加方法而桩没跟上，这里就红。
    """
    import node_front
    real = {m for m in dir(node_front.WorkerRegistry) if not m.startswith('_')}
    stub = {m for m in dir(_StubManager) if not m.startswith('_')}
    missing = real - stub
    assert not missing, '桩缺少注册表门面方法: %s' % sorted(missing)


def test_live_sid_resolves_mcp_key_to_live_worker(frontHttp):
    """反馈 2fe63903：MCP URL 键（首任 worker 的 sid）→ 当前活 worker。
    键对应 worker 换过（husk）时按 mcpKey 找活的；键本身就是活的直接返回。
    """
    import front_http
    class FakeMgr:
        def get(self, sid):
            if sid == 's-old':
                return {'sid': sid, 'archived': True}
            return None
        def list(self):
            return [{'sid': 's-new', 'kimiSessionId': 'K2', 'archived': False,
                     'mcpKey': 's-old'},
                    {'sid': 's-husk', 'kimiSessionId': 'K', 'archived': True,
                     'mcpKey': 's-husk'}]
    front_http.bind(FakeMgr(), 'tok-http', None)
    assert front_http._liveSid('s-old') == 's-new'
    assert front_http._liveSid('s-new') == 's-new'
    assert front_http._liveSid('s-gone') == 's-gone'   # 查不到原样返回


def test_front_http_mcp_requires_session_token(frontHttp):
    """反馈 415ffdb8②：新会话的 /mcp 必须带匹配的每会话令牌；共享 front
    令牌不够，避免别的进程代任务提交。"""
    import front_http
    class FakeMgr:
        def __init__(self):
            self.calls = []
        def get(self, sid):
            return {'sid': sid, 'archived': False, 'mcpToken': 'session-secret'}
        def list(self):
            return []
        def workerRequest(self, sid, method, suffix, body=None, timeout=30):
            self.calls.append(sid)
            return 200, {'result': {'ok': True}}
    mgr = FakeMgr()
    front_http.bind(mgr, 'tok-http', None)
    path = '/api/sessions/s1/mcp'
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
    status, _ = _req(frontHttp.port, 'POST', path, body)
    assert status == 403 and not mgr.calls
    status, _ = _req(frontHttp.port, 'POST', path, body,
                     extra={'X-Deskport-Session-Token': 'wrong'})
    assert status == 403 and not mgr.calls
    status, out = _req(frontHttp.port, 'POST', path, body,
                       extra={'X-Deskport-Session-Token': 'session-secret'})
    assert status == 200 and out['result'] == {'ok': True}
    assert mgr.calls == ['s1']


def test_front_http_mcp_legacy_session_still_accepts(frontHttp):
    """存量会话无 mcpToken：保持兼容（硬切会打断活跃任务的提交），记 WARN。"""
    import front_http
    class FakeMgr:
        def get(self, sid):
            return {'sid': sid, 'archived': False}
        def list(self):
            return []
        def workerRequest(self, sid, method, suffix, body=None, timeout=30):
            return 200, {'result': {'ok': True}}
    front_http.bind(FakeMgr(), 'tok-http', None)
    status, out = _req(frontHttp.port, 'POST', '/api/sessions/s1/mcp',
                       {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    assert status == 200 and out['result'] == {'ok': True}


def test_front_http_mcp_accepts_pending_worker_before_registry(frontHttp):
    """反馈 54a64712：kimi 在 waitWorkerReady 返回前就初始化 MCP，front
    注册表还没条目；从 pending spec 取会话令牌并代理，不能 404。"""
    import front_http
    class FakePool:
        def pendingSpec(self, sid):
            return {'sid': sid, 'mcpServers': [{
                'name': 'deskport', 'headers': [
                    {'name': 'X-Agent-Token', 'value': 'front-token'},
                    {'name': 'X-Deskport-Session-Token',
                     'value': 'pending-session-token'}]}]}
    class FakeMgr:
        pool = FakePool()
        def __init__(self):
            self.calls = []
        def get(self, sid):
            return None
        def workerRequest(self, sid, method, suffix, body=None, timeout=30):
            self.calls.append(sid)
            return 200, {'result': {'tools': [{'name': 'submit_result'}]}}
    mgr = FakeMgr()
    front_http.bind(mgr, 'tok-http', None)
    path = '/api/sessions/s-pending/mcp'
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
    status, out = _req(frontHttp.port, 'POST', path, body,
                       extra={'X-Deskport-Session-Token': 'pending-session-token'})
    assert status == 200 and out['result']['tools'][0]['name'] == 'submit_result'
    assert mgr.calls == ['s-pending']
    status, _ = _req(frontHttp.port, 'POST', path, body,
                     extra={'X-Deskport-Session-Token': 'wrong'})
    assert status == 403
