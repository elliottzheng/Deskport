# -*- coding: utf-8 -*-
"""M1 空轮自动唤醒（反馈 a08ae6be / c9335556① / 752734fa）：

连续 N=2 次空轮（0 工具 0 文本就结束）不直接收工——自动补一发唤醒 prompt
（事件流可见），唤醒次数用满仍空轮判楔死并上报主管；非空轮清零；被打断的轮
不计入空轮计数（不说明模型不响应）。
"""
import hashlib
import queue
import threading
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import leads_inbox
from modules import tasks_store as store
from modules import tasks_api
from modules import tasks_runner as runner
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'w' * 24
H = {'X-Agent-Token': TOKEN}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens',
                        lambda: [{'id': 't1', 'name': '测试智能体',
                                  'tokenHash': hashlib.sha256(TOKEN.encode()).hexdigest()}])
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    emitted = []
    monkeypatch.setattr(leads_inbox, 'emit',
                        lambda task, kind, text, ref=None: emitted.append((kind, text)))
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    monkeypatch.setattr(tasks_api.runner, '_startTask', lambda t, m: None)
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(nodesMod, '_healthModels',
                        {'at': 0.0, 'data': {}})
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), repo=repo, tmp=tmp_path,
                           emitted=emitted)


def _newRunning(env, **extra):
    task = {'id': 't-wake', 'title': '唤醒', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'running', 'lead': 'lead-1',
            'workspace': str(env.tmp / 'root'), 'node': 'local'}
    task.update(extra)
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    env.repo.setAgent(task['id'], {'queue': queue.Queue()})
    return task


class ScriptedClient:
    """逐条记账 prompt；可选在 prompt 里补一句终稿（模拟执行方恢复）。"""

    def __init__(self, task, stopReason='end_turn', speak=False):
        self.task = task
        self.texts = []
        self.stopReason = stopReason
        self.speak = speak

    def prompt(self, text, timeout=None):
        self.texts.append(text)
        if self.speak:
            runner._appendAssistantText(self.task, '好，继续干')
        return {'stopReason': self.stopReason}


def _statusTexts(task):
    return [e.get('text') or '' for e in task['events']
            if e.get('type') == 'status']


def test_two_empty_turns_auto_wake(env):
    """连续两次空轮 → 自动补发唤醒 prompt（唤醒轮仍空轮会继续补，最多
    EMPTY_TURN_MAX_WAKE=2 次后判楔死），事件流说明「已自动唤醒」。"""
    task = _newRunning(env)
    client = ScriptedClient(task)
    runner._promptOnce(task, client, '第一轮', False)
    assert client.texts == ['第一轮'], '第一次空轮不唤醒'
    runner._promptOnce(task, client, '第二轮', False)
    wakes = [t for t in client.texts if '继续推进' in t]
    assert len(wakes) == 2, '第二次空轮起自动唤醒，最多两次：%r' % client.texts
    assert any('自动唤醒（第 1/2 次）' in s for s in _statusTexts(task)), \
        _statusTexts(task)
    assert any('楔死' in s for s in _statusTexts(task)), '两次唤醒仍空轮 → 楔死'


def test_nonempty_turn_resets_streak(env):
    """唤醒后执行方恢复正常（有终稿）→ 计数清零，下一次空轮重新从 1 计。"""
    task = _newRunning(env)
    silent = ScriptedClient(task)
    speaking = ScriptedClient(task, speak=True)
    runner._promptOnce(task, silent, '空转一', False)
    runner._promptOnce(task, silent, '空转二', False)      # → 连续唤醒到楔死
    runner._promptOnce(task, speaking, '恢复', False)      # 有终稿：清零
    runner._promptOnce(task, silent, '又空转', False)      # streak=1：不唤醒
    assert len(silent.texts) == 5, silent.texts      # 3 次空转 + 2 次唤醒内嵌
    assert len(speaking.texts) == 1
    assert sum(1 for s in _statusTexts(task) if '楔死' in s) == 1


def test_wake_exhausted_marks_wedged(env):
    """唤醒次数用满仍空轮 → 判楔死：status 事件 + 主管收件箱 failure。"""
    task = _newRunning(env)
    client = ScriptedClient(task)
    for i in range(6):
        runner._promptOnce(task, client, '第 %d 轮' % i, False)
    assert any('楔死' in s for s in _statusTexts(task)), _statusTexts(task)
    assert any(kind == 'failure' and '楔死' in text
               for kind, text in env.emitted), env.emitted
    # 楔死后不再自动唤醒（只报一次）
    assert sum(1 for s in _statusTexts(task) if '楔死' in s) == 1


def test_cancelled_turn_not_counted(env):
    """被打断的轮（stopReason=cancelled）不计入空轮：连打两次不唤醒。"""
    task = _newRunning(env)
    client = ScriptedClient(task, stopReason='cancelled')
    runner._promptOnce(task, client, '打断一', False)
    runner._promptOnce(task, client, '打断二', False)
    assert client.texts == ['打断一', '打断二'], client.texts
    assert not any('自动唤醒' in s for s in _statusTexts(task))


def test_empty_verify_turn_does_not_consume_result_nudge(env):
    """反馈 4754f80a：验收空轮优先自动重试，不把 submit_result 追发次数
    浪费在 0 工具 0 文本的异常轮次上。"""
    task = _newRunning(env, expects='verify')
    client = ScriptedClient(task, stopReason='empty_response')
    runner._promptOnce(task, client, '第一轮空转', False)
    assert task.get('resultNudged') is not True
    assert not any('submit_result' in (e.get('text') or '')
                   for e in task['events'] if e.get('type') == 'user')
    assert any('stopReason=empty_response' in s for s in _statusTexts(task)), _statusTexts(task)
    runner._promptOnce(task, client, '第二轮空转', False)
    assert task.get('resultNudged') is not True
    assert any('继续推进' in t for t in client.texts), client.texts


def test_prior_lasttext_does_not_mask_empty_turns(env):
    """反馈 3e620007③：先有正常文本输出（lastText 跨轮保留），下一轮
    0 工具 0 文本仍须判空轮 → 自动唤醒 → 楔死上报。"""
    task = _newRunning(env)
    speaking = ScriptedClient(task, speak=True)
    empty = ScriptedClient(task)
    runner._promptOnce(task, speaking, '正常一轮', False)
    assert task['lastTurn']['empty'] is False
    assert (task.get('lastText') or '').strip()
    for i in range(4):
        runner._promptOnce(task, empty, '空轮 %d' % i, False)
    assert task['lastTurn']['empty'] is True
    assert any('自动唤醒（第 1/2 次）' in s for s in _statusTexts(task)), \
        _statusTexts(task)
    assert any('楔死' in s for s in _statusTexts(task)), _statusTexts(task)
    assert any(kind == 'failure' and '楔死' in text
               for kind, text in env.emitted), env.emitted


def test_nonempty_verify_turn_still_nudges_result(env):
    task = _newRunning(env, expects='verify')
    client = ScriptedClient(task, speak=True)
    runner._promptOnce(task, client, '正常验收但没提交', False)
    assert task.get('resultNudged') is True
    assert any('submit_result' in (e.get('text') or '')
               for e in task['events'] if e.get('type') == 'user')
