# -*- coding: utf-8 -*-
"""联邦复合节点单发 exec：Hub 转发、成员精确查找、节点令牌与错误脱敏。"""
import config as configMod

import test_agent_federation as federationTests
from test_agent_federation import NODE, TOKEN_HASH, MemberResp, post

env = federationTests.env


def test_composite_exec_routes_to_member_node_proxy(env):
    body = {'exit': 0, 'out': 'child-host\n', 'err': '', 'timedOut': False,
            'reason': '', 'durationMs': 2, 'timeoutSec': 5, 'pid': 123}
    env.stub.script = [('resp', MemberResp(200, body))]
    resp = post(env.client, '/api/agent/ssh/exec',
                {'node': 'XMU/codexmu', 'command': 'hostname',
                 'cwd': '/srv/codex', 'timeoutSec': 5})
    assert resp.status_code == 200
    got = resp.get_json()
    for key, value in body.items():
        assert got[key] == value
    assert got['node'] == got['host'] == 'XMU/codexmu'
    assert got['via'] == 'federation' and got['member'] == 'XMU'
    call = env.stub.seen[0]
    assert call['url'] == 'http://10.0.0.9:6789/api/agent/nodes/codexmu/exec'
    assert call['json'] == {'node': 'XMU/codexmu', 'command': 'hostname',
                            'cwd': '/srv/codex', 'timeoutSec': 5}
    assert call['headers']['X-Deskport-Token'] == 'tok-member-1'
    assert call['timeout'] == (8, 13)


def test_composite_exec_unknown_child_returns_404(env):
    env.stub.script = [('resp', MemberResp(404, {'error': '节点不存在'}))]
    resp = post(env.client, '/api/agent/ssh/exec',
                {'node': 'XMU/ghost', 'command': 'hostname'})
    assert resp.status_code == 404 and env.stub.seen[0]['url'].endswith('/ghost/exec')


def test_composite_exec_unknown_member_does_not_fall_back(env):
    resp = post(env.client, '/api/agent/ssh/exec',
                {'node': 'ghost/codexmu', 'command': 'hostname'})
    assert resp.status_code == 404 and env.stub.seen == []


def test_member_node_proxy_requires_full_scope_and_known_node(env, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens', lambda: [{
        'id': 'phone', 'name': '手机', 'tokenHash': TOKEN_HASH,
        'scopes': ['share']}])
    assert env.client.post('/api/agent/nodes/codexmu/exec').status_code == 401
    assert post(env.client, '/api/agent/nodes/codexmu/exec',
                {'command': 'hostname'}).status_code == 403
    monkeypatch.setattr(configMod, 'getAgentTokens', lambda: [{
        'id': 't1', 'name': '测试智能体', 'tokenHash': TOKEN_HASH}])
    for name in ('ghost', 'Codexmu'):
        assert post(env.client, '/api/agent/nodes/%s/exec' % name,
                    {'command': 'hostname'}).status_code == 404


def test_member_node_proxy_uses_node_token_and_channel(env, monkeypatch):
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(configMod, 'getAgentNodes', lambda: [dict(NODE)])
    calls = []

    def fakeRequest(node, method, path, payload=None, timeout=30, retry=True):
        calls.append((node, method, path, payload, timeout, retry))
        return 200, {'exit': 0, 'out': 'child\n', 'err': '', 'timedOut': False,
                     'reason': '', 'durationMs': 1, 'timeoutSec': 7, 'pid': 5}

    monkeypatch.setattr(nodesMod, 'nodeRequest', fakeRequest)
    resp = post(env.client, '/api/agent/nodes/codexmu/exec',
                {'command': 'hostname', 'cwd': '/work', 'timeoutSec': 7})
    assert resp.status_code == 200 and resp.get_json()['out'] == 'child\n'
    assert calls == [(NODE, 'POST', '/api/exec',
                      {'command': 'hostname', 'cwd': '/work', 'timeoutSec': 7},
                      12, False)]


def test_member_node_proxy_unreachable_and_error_hide_tokens(env, monkeypatch):
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(configMod, 'getAgentNodes', lambda: [dict(NODE)])

    def fail(*args, **kwargs):
        raise OSError('connect failed tok-child-node')

    monkeypatch.setattr(nodesMod, 'nodeRequest', fail)
    resp = post(env.client, '/api/agent/nodes/codexmu/exec', {'command': 'x'})
    assert resp.status_code == 502
    text = resp.get_data(as_text=True)
    assert 'tok-child-node' not in text and 'tok-member-1' not in text
    assert all('tok-child-node' not in (a.get('detail') or '') for a in env.audit)
    monkeypatch.setattr(nodesMod, 'nodeRequest',
                        lambda *a, **kw: (401, {'error': 'bad tok-child-node'}))
    resp = post(env.client, '/api/agent/nodes/codexmu/exec', {'command': 'x'})
    assert resp.status_code == 401 and 'tok-child-node' not in resp.get_data(as_text=True)
