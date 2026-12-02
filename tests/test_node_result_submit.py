# -*- coding: utf-8 -*-
"""提交面下沉（2026-11-30）：kimi 的 submit_result 落在本机 node，不再直连 hub。

背景：节点→hub 跨网不可达时（隧道 IP 失效/网段变动/防火墙），kimi 加载
MCP 失败后静默无工具——工具清单里直接没有 submit_result，每个工作项都卡
result_missing。改为本机提交：front 把 hub 注入的 deskport 条目改写成
127.0.0.1 的按会话端点，worker 收下结果写进入会话 ring，经 hub 已开着的
SSE 流（穿 SSH 隧道）回流，任务层走与 HTTP/MCP 同一个 task_result.submit。

覆盖：
  A. node_front._localMcpServers——URL/令牌头改写、非 deskport 条目透传；
  B. WorkerRegistry.create——spec 带 expects、改写后的 mcpServers、
     换手捡回旧 sid 落盘的结果（pendingResults）；
  C. worker /mcp——initialize/tools/list/tools/call、结果落盘与 ring
     事件、缺字段 isError、未知方法/工具。
"""
import json
import os
import sys
from types import SimpleNamespace

import pytest

NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'agent_node')


@pytest.fixture(autouse=True)
def _nodePath():
    """测试期间挂 sys.path，用完即还（勿退化成模块级 insert——会污染
    同进程其它测试对 agent_node 的包导入）。"""
    sys.path.insert(0, NODE_DIR)
    yield
    try:
        sys.path.remove(NODE_DIR)
    except ValueError:
        pass


class _StubSession:
    """替身 AcpSession：真 Ring（事件断言用），不碰真 kimi。"""

    def __init__(self, sid, cwd, mode, kimi_bin, title='', model=''):
        self.sid = sid
        self.cwd = cwd
        self.kimi_session_id = None
        self.stderr_lines = []
        self.last_active = 0
        from acp_session import Ring
        self.ring = Ring()

    def start(self, resume_session_id=None, mcp_servers=None):
        self.kimi_session_id = resume_session_id

    def stop(self):
        pass


def _registry(tmp_path, port=8622, token='node-tok'):
    import node_front
    return node_front.WorkerRegistry('kimi', str(tmp_path / 'data'),
                                     port, token)


# ---------------------------------------------------------------- A. 改写

def test_local_mcp_servers_rewrites_deskport_entry():
    """deskport 条目 → 127.0.0.1 按会话端点 + front 令牌；其余原样透传。"""
    import node_front
    servers = [
        {'type': 'http', 'name': 'deskport',
         'url': 'http://10.1.2.3:6789/api/mcp',
         'headers': [{'name': 'X-Deskport-Session-Token', 'value': 'task-tok'}]},
        {'type': 'http', 'name': 'other', 'url': 'http://elsewhere/mcp'},
        'not-a-dict',
    ]
    out = node_front._localMcpServers(servers, 's-abc', 8622, 'node-tok')
    assert out[0]['url'] == 'http://127.0.0.1:8622/api/sessions/s-abc/mcp'
    assert out[0]['headers'] == [{'name': 'X-Agent-Token', 'value': 'node-tok'}]
    assert out[1] == servers[1] and out[2] == 'not-a-dict'
    # 无令牌的 front：头清空（_authed 放行），url 照样改写
    bare = node_front._localMcpServers(
        [{'name': 'deskport', 'url': 'http://h/api/mcp'}], 's-x', 9000, '')
    assert bare[0]['url'] == 'http://127.0.0.1:9000/api/sessions/s-x/mcp'
    assert bare[0]['headers'] == []


# ---------------------------------------------------------------- B. create

def test_create_spec_carries_expects_and_rewritten_mcp(tmp_path, monkeypatch):
    """spec 带 expects 与改写后的 mcpServers（worker 据此给出工具 schema）。"""
    mgr = _registry(tmp_path)
    spawned = {}
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: spawned.update(sid=sid, spec=spec)
                        or SimpleNamespace(pid=7))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {
                            'kimiSessionId': 'session_x', 'attachSeq': 3,
                            'replayCount': 0}))
    monkeypatch.setattr(mgr.pool, 'readPort',
                        lambda sid: {'port': 9999, 'codeStamp': 'abc'})
    mgr.create('/mnt/x', 'auto', 't', None, 'm', expects='impl',
               mcp_servers=[{'name': 'deskport', 'url': 'http://hub/api/mcp'}])
    assert spawned['spec']['expects'] == 'impl'
    assert spawned['spec']['mcpServers'][0]['url'] == \
        'http://127.0.0.1:8622/api/sessions/%s/mcp' % spawned['sid']
    headers = spawned['spec']['mcpServers'][0]['headers']
    assert headers[0] == {'name': 'X-Agent-Token', 'value': 'node-tok'}
    assert headers[1]['name'] == 'X-Deskport-Session-Token'
    assert len(headers[1]['value']) == 32


def test_create_takes_pending_results_of_same_kimi_session(tmp_path,
                                                           monkeypatch):
    """换手捡回旧 sid 落盘的结果：按 kimiSessionId 匹配，捡走即删。"""
    mgr = _registry(tmp_path)
    spawned = {}
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: spawned.update(sid=sid, spec=spec)
                        or SimpleNamespace(pid=7))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {
                            'kimiSessionId': 'session_x', 'attachSeq': 3,
                            'replayCount': 0}))
    monkeypatch.setattr(mgr.pool, 'readPort',
                        lambda sid: {'port': 9999, 'codeStamp': 'abc'})
    wdir = tmp_path / 'data' / 'workers'
    wdir.mkdir(parents=True, exist_ok=True)
    (wdir / 'old-sid.result.json').write_text(json.dumps({
        'rid': 'r1', 'kimiSessionId': 'session_x', 'expects': 'impl',
        'result': {'summary': '补交的一份'}}), encoding='utf-8')
    (wdir / 'other.result.json').write_text(json.dumps({
        'rid': 'r2', 'kimiSessionId': 'session_other',
        'result': {'summary': '不该被捡走'}}), encoding='utf-8')
    h = mgr.create('/mnt/x', 'auto', 't', None, 'm',
                   kimi_session_id='session_x', fork=False, expects='impl')
    assert [r['rid'] for r in h.pendingResults] == ['r1']
    assert not (wdir / 'old-sid.result.json').exists()      # 捡走即删
    assert (wdir / 'other.result.json').exists()            # 不匹配的留着


def test_fork_does_not_inherit_source_pending_results(tmp_path, monkeypatch):
    """fork 新任务只复制上下文，不把来源任务的旧结果补交成新结果。"""
    mgr = _registry(tmp_path)
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: SimpleNamespace(pid=7))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {
                            'kimiSessionId': 'session_forked',
                            'attachSeq': 0, 'replayCount': 0}))
    monkeypatch.setattr(mgr.pool, 'readPort',
                        lambda sid: {'port': 9999, 'codeStamp': 'abc'})
    wdir = tmp_path / 'data' / 'workers'
    wdir.mkdir(parents=True, exist_ok=True)
    source_result = wdir / 'source.result.json'
    source_result.write_text(json.dumps({
        'rid': 'old', 'kimiSessionId': 'session_x', 'expects': 'impl',
        'result': {'summary': '来源任务旧结果'}}), encoding='utf-8')
    h = mgr.create('/mnt/x', 'auto', 't', None, 'm',
                   kimi_session_id='session_x', fork=True, expects='impl')
    assert h.pendingResults == []
    assert source_result.exists()


def test_remote_acp_ignores_replay_result_events():
    from modules.agent_nodes import RemoteAcpClient
    client = object.__new__(RemoteAcpClient)
    seen = []
    client.on_result = seen.append
    client._handleEvent({'type': 'result', 'replay': True,
                         'result': {'summary': '旧结果'}})
    assert seen == []
    client._handleEvent({'type': 'result', 'result': {'summary': '新结果'}})
    assert len(seen) == 1


# ---------------------------------------------------------------- C. worker /mcp

def _workerMcp(tmp_path, expects='impl'):
    import worker_main
    data_dir = str(tmp_path / 'data')
    os.makedirs(os.path.join(data_dir, 'workers'), exist_ok=True)
    session = _StubSession('s-mcp', '/tmp', 'auto', 'kimi')
    session.kimi_session_id = 'session_x'
    handler = worker_main._makeHandler(session, worker_main._State(),
                                       data_dir, 's-mcp', expects)
    return session, data_dir, handler._mcp


def test_worker_mcp_tools_list(tmp_path):
    """tools/list：submit_result + 按 expects 的入参 schema。"""
    _session, _dir, mcp = _workerMcp(tmp_path, 'impl')
    status, listed = mcp(None, {'jsonrpc': '2.0', 'id': 1,
                                'method': 'tools/list'})
    assert status == 200
    tool = listed['result']['tools'][0]
    assert tool['name'] == 'submit_result'
    assert 'commit' in tool['inputSchema']['properties']
    assert tool['inputSchema']['required'] == ['summary', 'commit', 'tests']
    # initialize / ping / 通知
    assert mcp(None, {'method': 'initialize', 'id': 2})[0] == 200
    assert mcp(None, {'method': 'ping', 'id': 3})[0] == 200
    assert mcp(None, {'method': 'notifications/initialized'})[0] == 202


def test_worker_mcp_call_records_result(tmp_path):
    """合法提交：ring 事件 + result.json + 回包带 rid。"""
    session, data_dir, mcp = _workerMcp(tmp_path, 'impl')
    ok = {'summary': '交付了 X', 'commit': 'abc1234',
          'tests': {'passed': 3, 'failed': 0, 'skipped': 0}}
    status, called = mcp(None, {'jsonrpc': '2.0', 'id': 3,
                                'method': 'tools/call',
                                'params': {'name': 'submit_result',
                                           'arguments': ok}})
    assert status == 200
    rid = called['result']['structuredContent']['rid']
    assert rid
    events = [e for e in session.ring.since(0) if e.get('type') == 'result']
    assert len(events) == 1 and events[0]['result'] == ok
    assert events[0]['rid'] == rid
    saved = json.loads(open(os.path.join(data_dir, 'workers',
                                         's-mcp.result.json'),
                            encoding='utf-8').read())
    assert saved['result'] == ok and saved['kimiSessionId'] == 'session_x'


def test_worker_mcp_call_rejects_bad_arguments(tmp_path):
    """缺字段/坏类型：isError + 逐字段 errors，不落盘不写 ring。"""
    session, _dir, mcp = _workerMcp(tmp_path, 'impl')
    status, bad = mcp(None, {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                             'params': {'name': 'submit_result',
                                        'arguments': {'summary': '缺 commit'}}})
    assert status == 200 and bad['result']['isError'] is True
    assert 'commit' in bad['result']['content'][0]['text']
    assert not [e for e in session.ring.since(0) if e.get('type') == 'result']
    # 坏 verdict / 坏 tests
    status, bad2 = mcp(None, {'jsonrpc': '2.0', 'id': 5,
                              'method': 'tools/call',
                              'params': {'name': 'submit_result',
                                         'arguments': {'summary': 'x',
                                                       'commit': 'abc1234',
                                                       'tests': 'nope'}}})
    assert bad2['result']['isError'] is True
    # 未知工具 / 未知方法 / 非 JSON-RPC
    status, unknown = mcp(None, {'jsonrpc': '2.0', 'id': 6,
                                 'method': 'tools/call',
                                 'params': {'name': 'other'}})
    assert unknown['result']['isError'] is True
    status, noMethod = mcp(None, {'jsonrpc': '2.0', 'id': 7,
                                  'method': 'nope/nope'})
    assert 'error' in noMethod
    assert mcp(None, 'not-a-dict')[0] == 400


def test_worker_mcp_verify_schema(tmp_path):
    """expects=verify：required 换成 verdict/target，校验同源。"""
    _session, _dir, mcp = _workerMcp(tmp_path, 'verify')
    status, listed = mcp(None, {'method': 'tools/list', 'id': 1})
    assert listed['result']['tools'][0]['inputSchema']['required'] == \
        ['verdict', 'target']
    status, bad = mcp(None, {'jsonrpc': '2.0', 'id': 2,
                             'method': 'tools/call',
                             'params': {'name': 'submit_result',
                                        'arguments': {'verdict': 'maybe',
                                                      'target': 'abc1234'}}})
    assert bad['result']['isError'] is True and 'verdict' in \
        bad['result']['content'][0]['text']


# ---------------------------------------------------------------- worker HTTP 认证（反馈 415ffdb8②）

def test_worker_http_requires_token(tmp_path):
    """worker /mcp 不能绕过 front：每 worker HTTP 令牌，X-Worker-Token
    缺失/错误 401，正确 200。旧 spec 无令牌仍兼容（_authed 放行）。"""
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    import worker_main

    data_dir = str(tmp_path / 'data')
    os.makedirs(os.path.join(data_dir, 'workers'), exist_ok=True)
    session = _StubSession('s-auth', '/tmp', 'auto', 'kimi')
    session.dead = False
    handler = worker_main._makeHandler(session, worker_main._State(),
                                       data_dir, 's-auth', 'impl', 'worker-secret')
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = 'http://127.0.0.1:%d/health' % server.server_address[1]
    try:
        try:
            urllib.request.urlopen(url, timeout=5)
            assert False, '无令牌必须 401'
        except urllib.error.HTTPError as e:
            assert e.code == 401
        req = urllib.request.Request(url, headers={'X-Worker-Token': 'worker-secret'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
    finally:
        server.shutdown()


def test_worker_request_sends_http_token(tmp_path, monkeypatch):
    """front→worker 的普通请求从 .port 取 httpToken 带上。"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import worker_pool

    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get('X-Worker-Token'))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        pool = worker_pool.WorkerPool('kimi', str(tmp_path))
        monkeypatch.setattr(pool, 'readPort', lambda sid: {
            'port': server.server_address[1], 'httpToken': 'tok-worker'})
        status, _data = pool.workerRequest('s1', 'GET', '/health')
        assert status == 200 and seen == ['tok-worker']
    finally:
        server.shutdown()


def test_worker_mcp_normalizes_stringified_nested_args(tmp_path):
    """反馈 7927d68e：node 侧 schema 允许 string，handleCall 落盘前还原。"""
    from mcp_submit import inputSchema
    assert inputSchema('impl')['properties']['tests']['type'] == ['object', 'string']
    session, data_dir, mcp = _workerMcp(tmp_path, 'impl')
    args = {'summary': '交付', 'commit': 'abc1234',
            'tests': json.dumps({'passed': 1, 'failed': 0, 'skipped': 0}),
            'gates': json.dumps({'structure': 'pass'}),
            'risks': json.dumps(['r1']), 'questions': json.dumps([])}
    status, called = mcp(None, {'jsonrpc': '2.0', 'id': 3,
                                'method': 'tools/call',
                                'params': {'name': 'submit_result',
                                           'arguments': args}})
    assert status == 200 and not called['result'].get('isError'), called
    saved = json.loads(open(os.path.join(data_dir, 'workers',
                                         's-mcp.result.json'),
                            encoding='utf-8').read())
    assert saved['result']['tests'] == {'passed': 1, 'failed': 0, 'skipped': 0}
    assert saved['result']['gates'] == {'structure': 'pass'}
    assert saved['result']['risks'] == ['r1']


@pytest.mark.parametrize('patch', [
    {'risks': [{'text': 'not a string'}]},
    {'risks': 'not-an-array'},
    {'gates': {'structure': 'skipped'}},
    {'tests': {'passed': True, 'failed': 0, 'skipped': 0}},
    {'commit': 'not-a-commit'},
])
def test_worker_mcp_rejects_invalid_args_before_receipt(tmp_path, patch):
    """反馈 de86124d：node 必须在回执前做 hub 同级校验，不能先回成功、
    再被 hub 异步拒收导致结果永不落工作项。"""
    session, data_dir, mcp = _workerMcp(tmp_path, 'impl')
    args = {'summary': '交付', 'commit': 'abc1234',
            'tests': {'passed': 1, 'failed': 0, 'skipped': 0}}
    args.update(patch)
    status, called = mcp(None, {'jsonrpc': '2.0', 'id': 3,
                                'method': 'tools/call',
                                'params': {'name': 'submit_result',
                                           'arguments': args}})
    assert status == 200 and called['result'].get('isError') is True, called
    assert not os.path.exists(os.path.join(data_dir, 'workers',
                                           's-mcp.result.json'))
    assert not [e for e in session.ring.since(0) if e.get('type') == 'result']
