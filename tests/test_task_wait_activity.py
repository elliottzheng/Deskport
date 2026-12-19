# -*- coding: utf-8 -*-
"""M2 /wait 活性摘要（反馈 6a08eddc）：执行方在干什么不用再拉全量 events
自己解析——currentTool / lastText 预览 / lastEventAt / 空轮计数 / 可用内存
都从 runner 内存态直接进 wait 响应。任务卡详情同样带上这些字段（cardExtras）。
"""
import hashlib
import queue
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import task_admission
from modules import tasks_store as store
from modules import tasks_api
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'a' * 24
H = {'X-Agent-Token': TOKEN}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens',
                        lambda: [{'id': 't1', 'name': '测试智能体',
                                  'tokenHash': hashlib.sha256(TOKEN.encode()).hexdigest()}])
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    monkeypatch.setattr(tasks_api.runner, '_startTask', lambda t, m: None)
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(nodesMod, '_healthModels',
                        {'at': 0.0, 'data': {}})
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), repo=repo, tmp=tmp_path)


def _newRunning(env, **extra):
    task = {'id': 't-act', 'title': '活性', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'running',
            'workspace': str(env.tmp / 'root'), 'node': 'local'}
    task.update(extra)
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    env.repo.setAgent(task['id'], {'queue': queue.Queue()})
    return task


def test_wait_response_carries_activity(env):
    """/wait 带 activity：当前工具、终稿预览、最后事件时间、空轮计数。"""
    task = _newRunning(env)
    task['_currentTool'] = {'name': 'Bash', 'since': 123.0}
    task['_emptyStreak'] = 2
    task['lastText'] = '正在下载数据' + 'x' * 300
    store.repo.append_event(task, 'status', text='开始执行')
    body = env.client.get('/api/tasks/%s/wait?timeout=1' % task['id'],
                          headers=H).get_json()
    act = body['activity']
    assert act['currentTool'] == 'Bash'
    assert act['currentToolSince'] == 123.0
    assert len(act['lastText']) == 200, '预览截到 200 字'
    assert act['lastText'] == ('正在下载数据' + 'x' * 300)[:200]
    assert act['lastEventAt'] > 0
    assert act['emptyTurns'] == 2
    assert isinstance(act['memoryMB'], int)


def test_task_detail_carries_card_extras(env):
    """任务卡详情带 currentTool / queuedMessages / backgroundProcs / memoryMB。"""
    task = _newRunning(env)
    task['_currentTool'] = {'name': 'Grep', 'since': 1.0}
    task['messageQueue'] = [{'id': 'm1', 'text': '排队中'}]
    task['_pendingTools'] = {'tools': [{'callId': 'c1', 'name': 'Bash'}],
                             'at': 1.0}
    detail = env.client.get('/api/tasks/%s' % task['id'],
                            headers=H).get_json()['task']
    assert detail['currentTool']['name'] == 'Grep'
    assert detail['queuedMessages'] == 1
    assert detail['backgroundProcs'] is None
    assert detail['pendingTools'] == [{'callId': 'c1', 'name': 'Bash'}]
    assert isinstance(detail['memoryMB'], int)


def test_available_memory_is_cached(env, monkeypatch):
    """availableMB 走 2 秒缓存：wait 频繁唤醒不会每次都真取内存。"""
    calls = []
    monkeypatch.setattr(task_admission, '_memCache', {'at': 0.0, 'mb': None})
    monkeypatch.setattr(task_admission, '_readAvailableMB',
                        lambda: (calls.append(1), 4096)[1])
    assert task_admission.availableMB() == 4096
    assert task_admission.availableMB() == 4096
    assert len(calls) == 1, '2 秒内复用缓存'
