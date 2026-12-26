# -*- coding: utf-8 -*-
"""联邦成员智能体面（反馈 1a847632）：exec/sftp 只读路由、kimi-sessions 代理、
节点能力标注与写拒绝——成员 HTTP 端点全部桩化（参考 test_federation_join），
不碰真实网络与 SSH。"""
import base64
import hashlib
import json
import os
from types import SimpleNamespace

import pytest
import requests as requestsLib

import config as configMod
from modules import agent_federation, events

TOKEN = 'tok-' + 'f' * 24
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
H = {'X-Agent-Token': TOKEN}
BASE = 'http://10.0.0.9:6789'

MEMBER = {'id': 'xmu1', 'name': 'XMU', 'base': BASE, 'token': 'tok-member-1',
          'terminal': True, 'apps': [], 'files': True, 'filesWrite': False,
          'models': [], 'model': '', 'maxRunning': None}

NODE = {'name': 'codexmu', 'url': 'http://127.0.0.1:9999',
        'token': 'tok-child-node', 'via': '', 'remote': '',
        'models': [], 'model': '', 'maxRunning': None}

_REAL_SESSION = agent_federation._session   # 打桩前的真件（端到端用例还原）


class MemberResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.headers = {'Content-Type': 'application/json'}

    def json(self):
        return self._body


class MemberStub:
    """agent_federation._session 的替身：记录出站调用并按脚本应答。

    script 每项是 ('resp', MemberResp) 或 ('exc', RequestException)；
    只剩一项时重复应答（同一用例多次调用同结果），耗尽即断言失败。"""

    def __init__(self, script=None):
        self.script = list(script or [])
        self.seen = []

    def _answer(self):
        assert self.script, '测试未预期成员被调用'
        item = self.script[0] if len(self.script) == 1 else self.script.pop(0)
        kind, val = item
        if kind == 'exc':
            raise val
        return val

    def post(self, url, json=None, headers=None, timeout=None):
        self.seen.append({'method': 'POST', 'url': url, 'json': json,
                          'headers': headers, 'timeout': timeout})
        return self._answer()

    def get(self, url, headers=None, timeout=None):
        self.seen.append({'method': 'GET', 'url': url,
                          'headers': headers, 'timeout': timeout})
        return self._answer()


@pytest.fixture
def env(tmp_path, monkeypatch):
    audit = []
    monkeypatch.setattr(configMod, 'getAgentTokens',
                        lambda: [{'id': 't1', 'name': '测试智能体',
                                  'tokenHash': TOKEN_HASH}])
    monkeypatch.setattr(configMod, 'getRemotes', lambda: [dict(MEMBER)])
    monkeypatch.setattr(configMod, 'getAgentNodes', lambda: [])
    monkeypatch.setattr(events, 'log',
                        lambda action, target='', result='ok', detail='', ip='',
                        **kw: audit.append({'action': action, 'target': target,
                                            'result': result, 'detail': detail}))
    # 健康模型缓存给新鲜空值：不触发后台探测线程（真实网络）
    import time as _time
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(nodesMod, '_healthModels',
                        {'at': _time.monotonic(), 'data': {}})
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    client = app.test_client()
    stub = MemberStub()
    monkeypatch.setattr(agent_federation, '_session', lambda: stub)
    return SimpleNamespace(client=client, app=app, audit=audit, stub=stub,
                           monkeypatch=monkeypatch)


def post(client, path, payload):
    return client.post(path, headers=H, data=json.dumps(payload),
                       content_type='application/json')


def test_sftp_list_routes_to_member(env):
    body = {'path': 'E:\\要带走的\\教研', 'entries': [
        {'name': 'a.txt', 'type': 'file'}], 'node': 'local', 'host': 'local'}
    env.stub.script = [('resp', MemberResp(200, body))]
    resp = post(env.client, '/api/agent/sftp/list',
                {'node': 'XMU', 'path': 'E:\\要带走的\\教研'})
    assert resp.status_code == 200
    assert resp.get_json()['entries'][0]['name'] == 'a.txt'
    call = env.stub.seen[0]
    assert call['url'] == BASE + '/api/agent/sftp/list'
    assert call['json']['node'] == 'local'
    assert 'host' not in call['json']
    assert call['json']['path'] == 'E:\\要带走的\\教研'
    assert call['headers']['X-Deskport-Token'] == 'tok-member-1'
    assert call['headers']['X-Deskport-From']
    assert call['timeout'] == (agent_federation.CONNECT_TIMEOUT,
                               agent_federation.BASE_READ_TIMEOUT)


def test_sftp_get_routes_to_member_by_id(env):
    body = {'ok': True, 'path': 'E:\\x\\a.txt', 'size': 3, 'total': 3,
            'offset': 0, 'node': 'local', 'host': 'local', 'contentB64': 'YWJj'}
    env.stub.script = [('resp', MemberResp(200, body))]
    resp = post(env.client, '/api/agent/sftp/get',
                {'node': 'xmu1', 'path': 'E:\\x\\a.txt', 'offset': 0,
                 'length': 1024})
    assert resp.status_code == 200 and resp.get_json()['contentB64'] == 'YWJj'
    assert env.stub.seen[0]['json']['length'] == 1024


def test_exec_routes_to_member_with_timeout_extension(env):
    body = {'exit': 0, 'out': 'bin\n', 'timedOut': False, 'reason': ''}
    env.stub.script = [('resp', MemberResp(200, body))]
    resp = post(env.client, '/api/agent/ssh/exec',
                {'node': 'XMU', 'command': 'ls', 'timeoutSec': 5,
                 'cwd': 'E:\\教研'})
    assert resp.status_code == 200 and resp.get_json()['out'] == 'bin\n'
    call = env.stub.seen[0]
    assert call['url'] == BASE + '/api/agent/ssh/exec'
    assert call['json'] == {'node': 'local', 'command': 'ls', 'timeoutSec': 5,
                            'cwd': 'E:\\教研'}
    assert call['timeout'] == (8, 13)   # 读超时按 timeoutSec 顺延，不半路掐断


def test_member_error_passthrough_untouched(env):
    err = '[WinError 3] 系统找不到指定的路径。: E:\\nope'
    env.stub.script = [('resp', MemberResp(404, {'error': err}))]
    resp = post(env.client, '/api/agent/sftp/list',
                {'node': 'XMU', 'path': 'E:\\nope'})
    assert resp.status_code == 404
    assert resp.get_json()['error'] == err
    assert any(a['action'] == 'agent.sftp.list' and a['result'] == 'fail'
               for a in env.audit)


def test_member_unreachable_is_502_and_token_stays_hidden(env):
    env.stub.script = [('exc', requestsLib.ConnectTimeout('timed out'))]
    resp = post(env.client, '/api/agent/sftp/list',
                {'node': 'XMU', 'path': 'E:\\x'})
    assert resp.status_code == 502
    body = resp.get_json()
    assert 'XMU' in body['error'] and 'timed out' in body['error']
    text = resp.get_data(as_text=True)
    assert 'tok-member-1' not in text      # 成员令牌绝不进日志/响应
    assert all('tok-member-1' not in (a.get('detail') or '')
               for a in env.audit)


@pytest.mark.parametrize('path,payload', [
    ('/api/agent/sftp/put', {'node': 'XMU', 'path': 'E:\\x\\y',
                             'contentB64': 'eA=='}),
    ('/api/agent/sftp/delete', {'node': 'XMU', 'path': 'E:\\x\\y'}),
    ('/api/agent/sftp/mkdir', {'node': 'XMU', 'path': 'E:\\x\\y'}),
    ('/api/agent/sftp/rename', {'node': 'XMU', 'from': 'E:\\x\\a',
                                'to': 'E:\\x\\b'}),
])
def test_write_ops_to_member_are_403_not_forwarded(env, path, payload):
    resp = post(env.client, path, payload)
    assert resp.status_code == 403
    assert '联邦成员智能体面一期只读' in resp.get_json()['error']
    assert env.stub.seen == []             # 绝不静默转发


def test_kimi_sessions_proxies_member_not_404(env):
    body = {'sessions': [{'id': 'session_9', 'title': 'T'}], 'node': '',
            'hint': 'x'}
    env.stub.script = [('resp', MemberResp(200, body))]
    resp = env.client.get('/api/tasks/kimi-sessions?node=XMU&cwd=docs&limit=5',
                          headers=H)
    assert resp.status_code == 200
    assert resp.get_json()['sessions'][0]['id'] == 'session_9'
    call = env.stub.seen[0]
    assert call['method'] == 'GET'
    assert call['url'] == BASE + '/api/tasks/kimi-sessions?cwd=docs&limit=5&offset=0'
    assert call['headers']['X-Deskport-Token'] == 'tok-member-1'


def test_kimi_sessions_unknown_node_still_404(env):
    resp = env.client.get('/api/tasks/kimi-sessions?node=ghost', headers=H)
    assert resp.status_code == 404 and '节点不存在' in resp.get_json()['error']
    assert env.stub.seen == []


def test_nodes_list_marks_member_capabilities(env):
    resp = env.client.get('/api/tasks/nodes', headers=H)
    assert resp.status_code == 200
    entry = next(n for n in resp.get_json()['nodes'] if n['name'] == 'XMU')
    assert entry['kind'] == 'federation'
    assert entry['capabilities'] == ['exec', 'sftp:ro', 'sessions']
    assert entry['hint']
    # 非联邦条目不带这两个字段（调用方按 kind 判断，不猜）
    others = [n for n in resp.get_json()['nodes'] if n['kind'] != 'federation']
    assert all('capabilities' not in n and 'hint' not in n for n in others)


def test_ssh_host_wins_over_same_named_member(env, monkeypatch):
    """解析顺序：agent 主机（本机/SSH）优先，联邦成员只在主机未命中时代劳。"""
    import modules.agent_api as agentApi
    entries = [{'id': 'h1', 'name': 'XMU', 'host': '10.9.9.9', 'port': 22}]
    monkeypatch.setattr(agentApi, 'hosts', SimpleNamespace(
        findHost=lambda hostId: next(
            (e for e in entries if e['id'] == hostId), None),
        repo=SimpleNamespace(all=lambda: entries),
        getConnection=lambda entry: None))
    calls = []

    def fakeExec(entry, command, timeoutSec, cwd=''):
        calls.append(command)
        return {'exit': 0, 'out': b'via-ssh\n', 'err': b'', 'timedOut': False,
                'reason': '', 'pid': None, 'truncated': False}
    monkeypatch.setattr(agentApi, '_execOnHost', fakeExec)
    resp = post(env.client, '/api/agent/ssh/exec',
                {'node': 'XMU', 'command': 'uptime'})
    assert resp.status_code == 200 and 'via-ssh' in resp.get_json()['out']
    assert calls == ['uptime']
    assert env.stub.seen == []


def test_unknown_host_after_member_miss_is_404(env):
    resp = post(env.client, '/api/agent/sftp/list',
                {'node': 'ghost', 'path': '/tmp'})
    assert resp.status_code == 404
    assert resp.get_json()['error'] == '主机不存在'
    assert 'availableHosts' in resp.get_json()
    assert env.stub.seen == []


def test_end_to_end_over_real_http_to_member(env, tmp_path, monkeypatch):
    """真的走 HTTP：hub 代理 → 成员 Flask 的 authGuard（联邦令牌全权身份）
    → 成员本机 sftp/exec（同 test_share_targets 的单进程成员桩法）。"""
    import threading
    from werkzeug.serving import make_server
    monkeypatch.setattr(agent_federation, '_session', _REAL_SESSION)
    monkeypatch.setattr(configMod, 'getFederationToken',
                        lambda: MEMBER['token'])
    (tmp_path / 'd').mkdir()
    (tmp_path / 'd' / 'a.txt').write_bytes(b'abc')
    server = make_server('127.0.0.1', 0, env.app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = 'http://127.0.0.1:%d' % server.server_port
        monkeypatch.setattr(configMod, 'getRemotes',
                            lambda: [dict(MEMBER, base=base)])
        resp = post(env.client, '/api/agent/sftp/list',
                    {'node': 'XMU', 'path': str(tmp_path / 'd')})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert [e['name'] for e in resp.get_json()['entries']] == ['a.txt']
        resp = post(env.client, '/api/agent/sftp/get',
                    {'node': 'XMU', 'path': str(tmp_path / 'd' / 'a.txt')})
        assert resp.status_code == 200
        assert base64.b64decode(resp.get_json()['contentB64']) == b'abc'
        resp = post(env.client, '/api/agent/ssh/exec',
                    {'node': 'XMU', 'command': 'echo fed-e2e'})
        assert resp.status_code == 200
        assert 'fed-e2e' in resp.get_json()['out']

        import socket
        import urllib.request
        from http.server import ThreadingHTTPServer
        monkeypatch.syspath_prepend(os.path.join(
            os.path.dirname(os.path.dirname(__file__)), 'agent_node'))
        import front_http
        front_http.bind(SimpleNamespace(), NODE['token'], None)
        nodeServer = ThreadingHTTPServer(('127.0.0.1', 0), front_http.Handler)
        nodeThread = threading.Thread(target=nodeServer.serve_forever, daemon=True)
        nodeThread.start()
        try:
            nodeBase = 'http://127.0.0.1:%d' % nodeServer.server_port
            monkeypatch.setattr(configMod, 'getAgentNodes',
                                lambda: [dict(NODE, url=nodeBase)])
            composite = post(env.client, '/api/agent/ssh/exec',
                             {'node': 'XMU/codexmu', 'command': 'hostname',
                              'timeoutSec': 5})
            assert composite.status_code == 200, composite.get_data(as_text=True)
            assert composite.get_json()['out'].strip() == socket.gethostname()
            req = urllib.request.Request(
                nodeBase + '/api/exec', data=json.dumps({
                    'command': 'hostname', 'timeoutSec': 5}).encode(),
                    headers={'X-Agent-Token': NODE['token'],
                             'Content-Type': 'application/json'}, method='POST')
            with urllib.request.urlopen(req, timeout=10) as direct:
                directBody = json.loads(direct.read().decode())
            for key in ('exit', 'timedOut', 'reason', 'out', 'err', 'timeoutSec'):
                assert composite.get_json()[key] == directBody[key]
        finally:
            nodeServer.shutdown()
            nodeThread.join(timeout=5)
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_script_exec_routes_to_member_with_all_fields(env):
    body = {'exit': 0, 'out': 'script-ok', 'err': '', 'timedOut': False,
            'reason': '', 'node': 'local', 'host': 'local'}
    env.stub.script = [('resp', MemberResp(200, body))]
    scriptB64 = base64.b64encode(b'echo script-ok').decode()
    resp = post(env.client, '/api/agent/ssh/exec',
                {'node': 'XMU', 'scriptB64': scriptB64, 'interpreter': 'powershell',
                 'args': ['a b'], 'cwd': 'E:\\work', 'timeoutSec': 7})
    assert resp.status_code == 200 and resp.get_json()['out'] == 'script-ok'
    call = env.stub.seen[0]
    assert call['url'] == BASE + '/api/agent/ssh/exec'
    assert call['json'] == {'node': 'local', 'scriptB64': scriptB64,
                            'interpreter': 'powershell', 'args': ['a b'],
                            'cwd': 'E:\\work', 'timeoutSec': 7}
    assert call['timeout'] == (8, 15)


def test_old_member_without_script_support_gets_clear_502(env):
    env.stub.script = [('resp', MemberResp(400, {'error': '缺少 command'}))]
    resp = post(env.client, '/api/agent/ssh/exec',
                {'node': 'XMU', 'scriptB64': base64.b64encode(b'echo x').decode()})
    assert resp.status_code == 502
    body = resp.get_json()
    assert body['code'] == 'member_script_unsupported'
    assert '不支持脚本执行' in body['error'] and 'XMU' in body['error']


def test_exec_member_response_keeps_requested_node_and_route(env):
    env.stub.script = [('resp', MemberResp(200, {
        'exit': 0, 'out': 'ok', 'err': '', 'timedOut': False, 'reason': '',
        'node': 'local', 'host': 'local'}))]
    resp = post(env.client, '/api/agent/ssh/exec',
                {'node': 'XMU', 'command': 'pwd'})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['node'] == body['host'] == 'XMU'
    assert body['via'] == 'federation' and body['member'] == 'XMU'


def test_member_capability_errors_are_actionable(env):
    env.stub.script = [('resp', MemberResp(403, {'error': 'denied'}))]
    resp = post(env.client, '/api/agent/sftp/list',
                {'node': 'XMU', 'path': '/root'})
    assert resp.status_code == 403
    body = resp.get_json()
    assert body['node'] == 'XMU' and body['via'] == 'federation'
    assert body['member'] == 'XMU'
    assert body['supportedActions'] == agent_federation.MEMBER_ACTIONS
    assert body['hint']


def test_federation_agent_node_sftp_and_sessions_errors(env):
    for method, path, payload in (
            ('post', '/api/agent/sftp/list', {'node': 'XMU/codexmu', 'path': '/'}),
            ('get', '/api/tasks/kimi-sessions?node=XMU/codexmu&cwd=/tmp', None),
            ('post', '/api/agent/sftp/put',
             {'node': 'XMU/codexmu', 'path': '/tmp/x', 'contentB64': 'eA=='})):
        kw = {'headers': H}
        if payload is not None:
            kw.update(data=json.dumps(payload), content_type='application/json')
        resp = getattr(env.client, method)(path, **kw)
        assert resp.status_code in (403, 404)
        body = resp.get_json()
        assert body['node'] == 'XMU/codexmu'
        assert body['supportedActions'] == agent_federation.AGENT_NODE_ACTIONS
    assert env.stub.seen == []


def test_nodes_health_fields_and_default_model_merge(env, monkeypatch):
    import time
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(configMod, 'getAgentNodes', lambda: [
        {'name': 'codexmu', 'via': '', 'models': [], 'model': 'm-default'}])
    monkeypatch.setattr(nodesMod, '_healthModels', {
        'at': time.monotonic(),
        'data': {'codexmu': {'models': ['m-default', 'm-fast'], 'default': 'm-fast',
                             'lastSeen': int(time.time())}}})
    body = env.client.get('/api/tasks/nodes', headers=H).get_json()
    node = next(n for n in body['nodes'] if n['name'] == 'codexmu')
    assert node['models'] == ['m-default', 'm-fast']
    assert node['defaultModel'] == 'm-default'
    assert node['online'] is True and node['lastSeen'] > 0
