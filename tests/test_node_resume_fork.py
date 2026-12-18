# -*- coding: utf-8 -*-
"""反馈 a9374d9b：重启后 resume 必须尊重 fork，陈旧审批 404 不是任务错误。"""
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


def test_resume_honors_fork_when_worker_dead(tmp_path, monkeypatch):
    mgr = _registry(tmp_path)
    kid = 'session_old'
    mgr._sessions['old'] = {'sid': 'old', 'cwd': '/x', 'mode': 'auto',
                            'title': '', 'model': '', 'kimiSessionId': kid,
                            'createdAt': 1, 'lastActive': 1, 'running': False,
                            'dead': True, 'exitCode': None, 'seq': 0,
                            'archived': True, 'worker': {'port': 1}}
    spawned = {}
    monkeypatch.setattr(mgr.pool, 'workerAlive', lambda sid: None)
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: spawned.update(sid=sid, spec=spec)
                        or SimpleNamespace(pid=9))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {
                            'kimiSessionId': 'session_forked', 'attachSeq': 0,
                            'replayCount': 0}))
    monkeypatch.setattr(mgr.pool, 'readPort', lambda sid: {'port': 2})
    mgr.create('/x', 'auto', '', kid, '', kimi_session_id=kid, fork=True)
    assert spawned['spec']['kimiSessionId'] == kid
    assert spawned['spec']['fork'] is True


def test_ensure_live_payload_preserves_context_and_no_fork(monkeypatch):
    """_ensureLive 重建节点会话：expects/title/model/effort/mcpServers 保真，
    sessionId 为当前会话且显式 fork=False（load 语义，不产生新副本）。"""
    from modules import agent_nodes as nodesMod
    client = nodesMod.RemoteAcpClient(
        cwd='/mnt/x', mode='auto', node='n', model='m1', effort='high',
        expects='impl', title='实施任务', kimi_session_id='k-orig', fork=True)
    client.node_sid = 'n1'
    client.session_id = 'k-cur'
    servers = [{'type': 'http', 'name': 'deskport',
                'url': 'http://h/api/mcp'}]
    client.mcp_servers = servers
    sent = {}

    def fakeRequest(node, method, path, payload=None, timeout=30):
        sent.update(method=method, path=path, payload=payload)
        return 200, {'sid': 'n2', 'kimiSessionId': 'k-cur', 'attachSeq': 4}

    monkeypatch.setattr(nodesMod, 'nodeRequest', fakeRequest)
    monkeypatch.setattr(nodesMod, 'findNode',
                        lambda name: {'name': name, 'url': 'http://x'})
    client._ensureLive()
    assert sent['method'] == 'POST' and sent['path'] == '/api/sessions'
    p = sent['payload']
    assert p['cwd'] == '/mnt/x' and p['mode'] == 'auto'
    assert p['sessionId'] == 'k-cur'
    assert p['model'] == 'm1' and p['effort'] == 'high'
    assert p['expects'] == 'impl' and p['title'] == '实施任务'
    assert p['mcpServers'] == servers
    assert p['fork'] is False
    assert client.node_sid == 'n2' and client.session_id == 'k-cur'
    assert client.attachSeq == 4


def test_prompt_410_after_reattach_raises_with_clear_error(monkeypatch):
    """重试仍 410（本轮已自动接续过）：抛明确错误，不无限循环。"""
    from modules import agent_nodes as nodesMod
    client = nodesMod.RemoteAcpClient(cwd='/tmp', node='n', prompt_timeout=5)
    client.node_sid = 's1'
    client.session_id = 'k1'
    client._turnEvent = __import__('threading').Event()
    calls = []

    def fakeRequest(node, method, path, payload=None, timeout=30):
        calls.append((method, path))
        if method == 'POST' and path == '/api/sessions':
            return 200, {'sid': 's2', 'kimiSessionId': 'k1'}
        if path.endswith('/prompt'):
            return 410, {'error': '进程已回收'}
        return 200, {}

    monkeypatch.setattr(nodesMod, 'nodeRequest', fakeRequest)
    monkeypatch.setattr(nodesMod, 'findNode',
                        lambda name: {'name': name, 'url': 'http://x'})
    try:
        client.prompt('继续', timeout=5)
        raise AssertionError('应抛错')
    except RuntimeError as e:
        assert '410' in str(e) and '自动接续后仍不可用' in str(e)
    creates = [c for c in calls if c == ('POST', '/api/sessions')]
    prompts = [c for c in calls if c[1].endswith('/prompt')]
    assert len(creates) == 1, '一轮最多自动接续一次'
    assert len(prompts) == 2, '首发 410 → 接续后重试一次'


def test_remote_acp_ignores_stale_permission_404(monkeypatch):
    from modules import agent_nodes
    client = object.__new__(agent_nodes.RemoteAcpClient)
    client.node_sid = 'node-sid'
    client.session_id = 'kimi-sid'
    client.stderr_lines = []
    client.on_permission = lambda params, requestId: 'opt-allow'
    client._node = lambda: {'url': 'http://node'}
    monkeypatch.setattr(agent_nodes, 'nodeRequest',
                        lambda *a, **k: (404, {'ok': False}))
    client._handleEvent({'type': 'permission_request', 'requestId': '1',
                         'title': 'Bash', 'callId': 'c1', 'args': '{}',
                         'options': [], 'paths': []})
    assert client.stderr_lines == []


@pytest.mark.parametrize('code', [404, 409])
def test_remote_acp_stream_stops_on_missing_or_archived(monkeypatch, code):
    import urllib.error
    from modules import agent_nodes
    client = object.__new__(agent_nodes.RemoteAcpClient)
    client._closed = False
    client.attachSeq = 0
    client.node_sid = 'node-sid'
    client._node = lambda: {'url': 'http://node'}

    def gone(*args, **kwargs):
        raise urllib.error.HTTPError('http://node', code, 'gone', {}, None)

    client._openStream = gone
    monkeypatch.setattr(agent_nodes.time, 'sleep',
                        lambda *_: pytest.fail('终止状态不应继续重连'))
    client._streamLoop()
