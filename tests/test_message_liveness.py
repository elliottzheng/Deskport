# -*- coding: utf-8 -*-
"""消息投递的节点活性闸门（反馈 deb5de03 / fea5a8fb）。

waiting 不等于节点空闲：幽灵回合/迟到 turn_end 会让 hub 提前收轮。直 wake
前问节点 running 三态——True/未知都入队走 drain；会话加载被占用超时则
fork 当前会话接手（主管侧没有 fork 选项）。
"""
import queue
from types import SimpleNamespace

import pytest
from flask import Flask

from modules import session_adopt
from modules import tasks_api
from modules import tasks_store as store
from modules.tasks_store import TaskRepository


@pytest.fixture(autouse=True)
def _appContext():
    with Flask(__name__).app_context():
        yield


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', r)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    return r


def _waiting(repo, state):
    task = {'id': 't1', 'prompt': 'x', 'status': 'waiting',
            'sessionId': 's1', 'seq': 0}
    repo.put(task)
    client = SimpleNamespace(sessionRunningStrict=lambda: state)
    agent = {'queue': queue.Queue(), 'client': client, 'perm': None}
    repo.setAgent('t1', agent)
    return task, agent


@pytest.mark.parametrize('state', [True, None])
def test_waiting_message_queues_when_node_running_or_unknown(repo, state):
    """节点还在跑/查不到：不能直 wake 另起回合，入队等 runner 撞忙处理。"""
    task, agent = _waiting(repo, state)
    payload, code = tasks_api.deliverMessage(task, 'hello', 'queue')
    assert code == 202 and payload.get('queued') is True
    assert task['messageQueue'][0]['text'] == 'hello'
    assert agent['queue'].get_nowait()['type'] == 'drain'
    assert task['status'] == 'waiting'


def test_waiting_message_wakes_only_when_node_confirms_idle(repo):
    task, agent = _waiting(repo, False)
    payload, code = tasks_api.deliverMessage(task, 'hello', 'queue')
    assert code == 202 and payload.get('ok') is True
    assert not task.get('messageQueue')
    assert agent['queue'].get_nowait()['type'] == 'message'
    assert task['status'] == 'running'


# ---------------------------------------------------------------- 占用自动 fork

class _ForkClient:
    node_name = 'ai-xmyz'
    kimi_session_id = 'original'
    fork = False

    def __init__(self, first_error):
        self.first_error = first_error
        self.calls = []

    def start(self, session_id=None):
        self.calls.append(session_id)
        if len(self.calls) == 1 and self.first_error:
            raise RuntimeError(self.first_error)
        return 'forked-session'


def test_start_session_forks_current_session_on_occupancy_timeout():
    client = _ForkClient('会话加载超时（60s）：可能正被其他 Kimi 进程占用，请改用 fork 接手')
    task = {'id': 't1', 'node': 'ai-xmyz', 'sessionId': 'current-session'}
    assert session_adopt.startSession(client, task) == 'forked-session'
    assert client.calls == ['current-session', None]
    assert client.fork is True
    assert client.kimi_session_id == 'current-session'


def test_start_session_does_not_retry_first_adoption_timeout():
    client = _ForkClient('会话加载超时（60s）：可能正被其他 Kimi 进程占用，请改用 fork 接手')
    task = {'id': 't1', 'node': 'ai-xmyz', 'sessionId': ''}
    with pytest.raises(RuntimeError):
        session_adopt.startSession(client, task)
    assert client.calls == [None]


def test_start_session_does_not_fork_on_unrelated_error():
    client = _ForkClient('ACP 启动失败: model not found')
    task = {'id': 't1', 'node': 'ai-xmyz', 'sessionId': 'current-session'}
    with pytest.raises(RuntimeError):
        session_adopt.startSession(client, task)
    assert client.calls == ['current-session']


def test_close_uses_kimi_session_id_when_session_id_missing(repo, monkeypatch):
    """接回失败还没来得及写 sessionId 的任务，close 仍须释放原始 kimi
    会话（反馈 db1a1f25），不能只关 hub 侧。"""
    from modules import agent_nodes
    calls = []
    monkeypatch.setattr(agent_nodes, 'shutdownNodeSession',
                        lambda node, sid: calls.append((node, sid)) or True)
    task = {'id': 't2', 'prompt': 'x', 'status': 'failed',
            'node': 'ai-xmyz', 'kimiSessionId': 'K', 'sessionId': ''}
    repo.put(task)
    payload, code = tasks_api.closeTaskCore(task)
    assert code == 200 and payload['ok'] is True
    assert calls == [('ai-xmyz', 'K')]
