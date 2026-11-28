# -*- coding: utf-8 -*-
"""M1 投递链路（反馈 c9335556②）：会话楔死时消息不能静默排队。

形态：状态 running 但会话线程卡死（prompt 永不返回）——主控连发消息全部在
持久队列里排队、事件流停更。巡检两段处理：先 cancel 尝试解开（轮末 drain
恢复投递），仍无活动判 failed 并带明确错误（后续 message 得到 409 点名）。

活跃度看 lastActiveAt 与流水 mtime 二者最大值——assistant_chunk 只进流水
不进事件，长文本生成不能误判。
"""
import os
import queue
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import leads_inbox
from modules import task_health
from modules import tasks_store as store
from modules import tasks_api
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'g' * 24
H = {'X-Agent-Token': TOKEN}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens',
                        lambda: [{'id': 't1', 'name': '测试智能体',
                                  'tokenHash': __import__('hashlib').sha256(
                                      TOKEN.encode()).hexdigest()}])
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


class StuckClient:
    """卡死的会话线程持有的客户端：cancel 被调用但回合永远不返回。"""

    def __init__(self):
        self.cancels = 0

    def cancel(self):
        self.cancels += 1


def _running(env, **extra):
    task = {'id': 't-wedge', 'title': '楔死', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'running', 'lead': 'lead-1',
            'workspace': str(env.tmp / 'root'), 'node': 'local'}
    task.update(extra)
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    agent = {'queue': queue.Queue(), 'client': StuckClient()}
    env.repo.setAgent(task['id'], agent)
    return task, agent['client']


def _touchLog(env, task):
    os.makedirs(os.path.dirname(env.repo.log_path(task)), exist_ok=True)
    with open(env.repo.log_path(task), 'a', encoding='utf-8') as f:
        f.write('{"type": "assistant_chunk", "text": "x"}\n')


def test_idle_running_session_gets_cancelled_first(env):
    """running 超过阈值无活动 → 先 cancel（解开卡死回合，轮末恢复投递）。"""
    task, client = _running(env, lastActiveAt=time.time() - 1000)
    task_health.tick(time.time())
    assert client.cancels == 1, '第一跳只打断，不判失败'
    assert task.get('status') == 'running'
    assert any('已尝试打断' in (e.get('text') or '')
               for e in task['events'] if e.get('type') == 'status')


def test_cancel_ineffective_marks_failed(env):
    """打断后宽限内仍无活动 → 判 failed，错误点名原因且可操作。"""
    task, _client = _running(env, lastActiveAt=time.time() - 2000)
    task_health.tick(time.time())       # 第一跳：cancel
    assert task.get('status') == 'running'
    task_health.tick(time.time() + task_health.WEDGE_CANCEL_GRACE_SEC + 5)
    assert task.get('status') == 'failed', task.get('status')
    assert '楔死' in (task.get('error') or ''), task.get('error')
    assert any(e.get('type') == 'error' for e in task['events'])
    # 判失败后 message 得到明确 409，而不是静默排队
    r = env.client.post('/api/tasks/%s/message' % task['id'], headers=H,
                        data='{"text": "还活着吗"}',
                        content_type='application/json')
    assert r.status_code == 409, r.get_json()
    assert 'failed' in r.get_json()['error']


def test_recovered_after_cancel_is_not_failed(env):
    """cancel 生效（新事件到达）→ 不判失败，打断标记随后被清。"""
    task, client = _running(env, lastActiveAt=time.time() - 2000)
    task_health.tick(time.time())       # 第一跳：cancel
    assert client.cancels == 1
    store.repo.append_event(task, 'status', text='这轮结束，等你继续')
    task_health.tick(time.time() + task_health.WEDGE_CANCEL_GRACE_SEC + 5)
    assert task.get('status') == 'running', '恢复中的会话不判失败'
    assert task.get('_wedgeAskedAt') == 0, '标记应已清'


def test_streaming_turn_is_not_wedged(env):
    """长文本生成：chunk 只进流水不进事件，流水 mtime 新鲜不算无活动。"""
    task, client = _running(env, lastActiveAt=time.time() - 2000)
    _touchLog(env, task)
    task_health.tick(time.time())
    assert client.cancels == 0, '流水在写不能误判楔死'


def test_orphan_within_grace_is_not_failed(env):
    """刚失去客户端还在宽限内：不抢在线程退出路径前判失败。"""
    now = time.time()
    task = {'id': 't-orphan2', 'title': '刚失联', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'running', 'lead': 'lead-1',
            'workspace': str(env.tmp / 'root'), 'node': 'local',
            'lastActiveAt': now - task_health.WEDGE_IDLE_SEC - 10}
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    task_health.tick(now)
    assert task.get('status') == 'running', '宽限内交给线程退出路径收尾'


def test_no_client_fails_after_grace(env):
    """反馈 53e37c0c：没有活客户端（进程 defunct/线程已退出）不能永远 running。
    正常线程退出会立刻收尾；宽限后仍 running 则由巡检判 failed 并点名。"""
    task, client = _running(env, lastActiveAt=time.time() - 5000)
    with env.repo.lock:
        env.repo.dropAgent(task['id'])
    task_health.tick(time.time())
    assert client.cancels == 0, '没有客户端可打断'
    assert task.get('status') == 'failed', task.get('status')
    assert '失联' in (task.get('error') or ''), task.get('error')
