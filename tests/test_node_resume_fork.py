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
