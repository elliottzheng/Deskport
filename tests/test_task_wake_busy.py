# -*- coding: utf-8 -*-
"""M7 paused 唤醒 failed（反馈 6a312676）：唤醒消息反而 failed、原文丢失。

节点上还挂着上一轮的残留回合时，唤醒后的第一个 prompt 被 409 打回，撞忙重投
耗尽后任务直接 failed。两段修：唤醒前先打断残留回合并有界等待（唤醒成功）；
busy 失败不烧消息——回持久化队列 + 可操作错误（重新发消息唤醒时先投它）。
"""
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from modules import task_wake, tasks_store as store
from modules.tasks_store import TaskRepository


@pytest.fixture
def repo(tmp_path, monkeypatch):
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    return repo


class NodeClient:
    """带 sessionRunning 探针的节点客户端（RemoteAcpClient 同款接口）。"""

    def __init__(self, running=True, stopAfter=None):
        self.running = running
        self.stopAfter = stopAfter      # 多少次探针后旧回合结束
        self.probes = 0
        self.cancels = 0

    def sessionRunning(self):
        self.probes += 1
        if self.stopAfter is not None and self.probes > self.stopAfter:
            self.running = False
        return self.running

    def cancel(self):
        self.cancels += 1


def _task(repo):
    task = {'id': 't-wake7', 'title': '唤醒', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'queued', 'sessionId': 'sess-1',
            'workspace': '/tmp', 'node': 'remote'}
    with repo.lock:
        repo.tasks[task['id']] = task
    return task


def test_prelude_cancels_leftover_turn_before_wake(repo, monkeypatch):
    """残留回合在跑 → 先打断并等它结束，再投递唤醒消息（不撞 409）。"""
    monkeypatch.setattr(task_wake, 'RESUME_BUSY_WAIT_SEC', 10)
    task = _task(repo)
    client = NodeClient(running=True, stopAfter=2)   # 第 3 次探针起结束
    calls = []

    def promptOnce(task, client, text, first=False):
        calls.append(text)
        return True

    task_wake.wakeSession(task, client, '接着跑', promptOnce,
                          lambda task, client: None)
    assert client.cancels == 1, '唤醒前应打断残留回合'
    assert calls == ['接着跑']
    assert any('残留回合' in (e.get('text') or '')
               for e in task['events'] if e.get('type') == 'status')


def test_prelude_skipped_when_session_idle(repo):
    """会话空闲（没有残留回合）→ 不打断、不等待，直接投递。"""
    task = _task(repo)
    client = NodeClient(running=False)
    calls = []

    def promptOnce(task, client, text, first=False):
        calls.append(text)
        return True

    task_wake.wakeSession(task, client, '接着跑', promptOnce,
                          lambda task, client: None)
    assert client.cancels == 0
    assert calls == ['接着跑']


def test_busy_failure_requeues_message_and_reraises(repo):
    """busy 失败：唤醒消息回持久化队列 + 可操作 status 事件，异常照常上抛
    （任务 failed 但消息不丢，下次唤醒先投它）。"""
    task = _task(repo)
    client = NodeClient(running=False)
    drained = []

    def promptOnce(task, client, text, first=False):
        raise RuntimeError('远端会话持续繁忙：会话正在执行，请稍候')

    with pytest.raises(RuntimeError, match='持续繁忙'):
        task_wake.wakeSession(task, client, '重要的唤醒消息', promptOnce,
                              lambda task, client: drained.append(1))
    queued = task.get('messageQueue') or []
    assert len(queued) == 1 and queued[0]['text'] == '重要的唤醒消息'
    assert any('消息已保留在队列' in (e.get('text') or '')
               for e in task['events'] if e.get('type') == 'status')


def test_non_busy_failure_does_not_requeue(repo):
    """非 busy 异常（如 ACP 崩溃）原样上抛，不回队——回队会重复投递。"""
    task = _task(repo)
    client = NodeClient(running=False)

    def promptOnce(task, client, text, first=False):
        raise RuntimeError('ACP 进程已退出')

    with pytest.raises(RuntimeError, match='ACP 进程已退出'):
        task_wake.wakeSession(task, client, 'x', promptOnce,
                              lambda task, client: None)
    assert not task.get('messageQueue')


def test_wake_delivers_queued_messages_first(repo):
    """唤醒顺序：先清持久化队列（入队更早），再投唤醒消息本身。"""
    task = _task(repo)
    task['messageQueue'] = [{'id': 'm1', 'text': '更早排队的', 'at': 1.0,
                             'by': '面板', 'steer': False}]
    client = NodeClient(running=False)
    order = []

    def drain(task, client):
        order.append('drain')

    def promptOnce(task, client, text, first=False):
        order.append(text)
        return True

    task_wake.wakeSession(task, client, '唤醒消息', promptOnce, drain)
    assert order == ['drain', '唤醒消息']
