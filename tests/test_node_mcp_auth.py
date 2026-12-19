# -*- coding: utf-8 -*-
"""节点 MCP 每会话能力令牌（反馈 415ffdb8②）。

新会话：localMcpServers 注入 X-Deskport-Session-Token，node_front 条目持久化
mcpToken；续接同链继承（URL 稳定，工具不丢）。存量会话无 mcpToken → 不注入，
front 走兼容并 WARN（避免硬切打断活跃任务的 submit_result）。
"""
import os
import sys
from types import SimpleNamespace

import pytest

NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'agent_node')


@pytest.fixture(autouse=True)
def _nodePath():
    sys.path.insert(0, NODE_DIR)
    yield
    try:
        sys.path.remove(NODE_DIR)
    except ValueError:
        pass


def _registry(tmp_path):
    import node_front
    return node_front.WorkerRegistry('kimi', str(tmp_path / 'data'))


def _stubPool(mgr, monkeypatch, kid='K2'):
    specs = []
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: specs.append(spec)
                        or SimpleNamespace(pid=1))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {'kimiSessionId': kid}))
    monkeypatch.setattr(mgr.pool, 'readPort', lambda sid: {'port': 2})
    return specs


def _mcp():
    return [{'type': 'http', 'name': 'deskport',
             'url': 'http://hub/api/mcp', 'headers': []}]


def test_local_mcp_servers_injects_session_token():
    from mcp_submit import localMcpServers
    out = localMcpServers(_mcp(), 's1', 8622, 'front-token', 'session-token')
    headers = {h['name']: h['value'] for h in out[0]['headers']}
    assert headers == {'X-Agent-Token': 'front-token',
                       'X-Deskport-Session-Token': 'session-token'}
    assert out[0]['url'].endswith('/api/sessions/s1/mcp')


def test_local_mcp_servers_legacy_has_no_session_header():
    from mcp_submit import localMcpServers
    out = localMcpServers(_mcp(), 's1', 8622, 'front-token', '')
    assert out[0]['headers'] == [{'name': 'X-Agent-Token',
                                  'value': 'front-token'}]


def test_fresh_session_gets_random_mcp_token(tmp_path, monkeypatch):
    mgr = _registry(tmp_path)
    specs = _stubPool(mgr, monkeypatch)
    mgr.create('/x', 'auto', '', None, '', mcp_servers=_mcp())
    token = mgr.get(specs[0]['sid'])['mcpToken']
    assert len(token) == 32
    assert len(specs[0]['httpToken']) == 32
    headers = {h['name']: h['value'] for h in specs[0]['mcpServers'][0]['headers']}
    assert headers['X-Deskport-Session-Token'] == token


def test_resume_inherits_mcp_token_from_husk(tmp_path, monkeypatch):
    mgr = _registry(tmp_path)
    mgr._sessions['s-old'] = {
        'sid': 's-old', 'cwd': '/x', 'mode': 'auto', 'title': '', 'model': '',
        'kimiSessionId': 'K', 'createdAt': 1, 'lastActive': 1,
        'running': False, 'dead': True, 'exitCode': None, 'seq': 0,
        'archived': True, 'worker': None,
        'mcpKey': 's-old', 'mcpToken': 'inherited-token'}
    specs = _stubPool(mgr, monkeypatch, kid='K2')
    mgr.create('/x', 'auto', '', None, '', kimi_session_id='K',
               mcp_servers=_mcp())
    entry = mgr.get(specs[0]['sid'])
    assert entry['mcpKey'] == 's-old'
    assert entry['mcpToken'] == 'inherited-token'
    headers = {h['name']: h['value'] for h in specs[0]['mcpServers'][0]['headers']}
    assert headers['X-Deskport-Session-Token'] == 'inherited-token'


def test_legacy_resume_stays_tokenless(tmp_path, monkeypatch):
    mgr = _registry(tmp_path)
    mgr._sessions['s-old'] = {
        'sid': 's-old', 'cwd': '/x', 'mode': 'auto', 'title': '', 'model': '',
        'kimiSessionId': 'K', 'createdAt': 1, 'lastActive': 1,
        'running': False, 'dead': True, 'exitCode': None, 'seq': 0,
        'archived': True, 'worker': None}
    specs = _stubPool(mgr, monkeypatch, kid='K2')
    mgr.create('/x', 'auto', '', None, '', kimi_session_id='K',
               mcp_servers=_mcp())
    entry = mgr.get(specs[0]['sid'])
    assert entry['mcpKey'] == 's-old'
    assert entry['mcpToken'] == ''
    assert all(h['name'] != 'X-Deskport-Session-Token'
               for h in specs[0]['mcpServers'][0]['headers'])


def test_resume_spec_loads_current_session_without_refork(tmp_path, monkeypatch):
    """续接当前会话：spec 加载 resume_session_id 且强制不 fork。

    新契约（反馈 3e620007）：fork 只作用于首次接手 kimiSessionId（无
    sessionId）；带 sessionId 的 resume/自动接续即使旧调用方带 fork=True
    也只 load 当前会话，避免重启/续接反复复制副本（旧 a9374d9b 契约作废）。
    """
    mgr = _registry(tmp_path)
    specs = _stubPool(mgr, monkeypatch, kid='current')
    mgr.create('/x', 'auto', '', 'current', '', kimi_session_id='original',
               fork=True, mcp_servers=_mcp())
    assert specs[0]['kimiSessionId'] == 'current'
    assert specs[0]['fork'] is False


def test_resume_spec_without_fork_keeps_fork_false(tmp_path, monkeypatch):
    """fork=False 场景回归：续接当前会话且调用方不求 fork 时 spec 同样不 fork。"""
    mgr = _registry(tmp_path)
    specs = _stubPool(mgr, monkeypatch, kid='current')
    mgr.create('/x', 'auto', '', 'current', '', kimi_session_id='original',
               fork=False, mcp_servers=_mcp())
    assert specs[0]['kimiSessionId'] == 'current'
    assert specs[0]['fork'] is False


def test_first_adoption_spec_forks_original(tmp_path, monkeypatch):
    mgr = _registry(tmp_path)
    specs = _stubPool(mgr, monkeypatch, kid='forked')
    mgr.create('/x', 'auto', '', None, '', kimi_session_id='original',
               fork=True, mcp_servers=_mcp())
    assert specs[0]['kimiSessionId'] == 'original'
    assert specs[0]['fork'] is True
