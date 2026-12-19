# -*- coding: utf-8 -*-
"""轮末未收尾工具（反馈 3e620007③）+ 空轮判定只看本轮窗口。"""
import hashlib
import queue
from types import SimpleNamespace

import pytest

import config as configMod
from modules import command_view
from modules import events as eventsMod
from modules import leads_inbox
from modules import tasks_api
from modules import tasks_runner as runner
from modules import tasks_store as store
from modules import task_turn_guard
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 't' * 24


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens',
                        lambda: [{'id': 't1', 'name': '测试智能体',
                                  'tokenHash': hashlib.sha256(
                                      TOKEN.encode()).hexdigest()}])
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    emitted = []
    monkeypatch.setattr(leads_inbox, 'emit',
                        lambda task, kind, text, ref=None:
                        emitted.append((kind, text)))
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    monkeypatch.setattr(tasks_api.runner, '_startTask', lambda t, m: None)
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(nodesMod, '_healthModels', {'at': 0.0, 'data': {}})
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), repo=repo, tmp=tmp_path,
                           emitted=emitted)


def _newTask(env, **extra):
    task = {'id': 't-pending', 'title': '未收尾', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'running', 'lead': 'lead-1',
            'workspace': str(env.tmp / 'root'), 'node': 'local'}
    task.update(extra)
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    env.repo.setAgent(task['id'], {'queue': queue.Queue()})
    return task


class ToolClient:
    def __init__(self, task, updates=(), speak='', result=None):
        self.task = task
        self.updates = list(updates)
        self.speak = speak
        self.result = result or {'stopReason': 'end_turn'}

    def prompt(self, text, timeout=None):
        for update in self.updates:
            runner._handleAcpUpdate(self.task, update)
        if self.speak:
            runner._appendAssistantText(self.task, self.speak)
        return dict(self.result)


class EmptyClient:
    def prompt(self, text, timeout=None):
        return {'stopReason': 'end_turn'}


def _pendingEvent(task):
    return task.get('_pendingTools')


def test_turn_end_pending_tool_sets_marker_and_alerts_lead(env):
    task = _newTask(env)
    client = ToolClient(task, updates=[
        {'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
         'title': 'Bash', 'status': 'pending', 'rawInput': {'command': 'ls'}},
    ], speak='开始检查')
    runner._promptOnce(task, client, '第一轮', False)
    assert task['status'] == 'waiting'
    marker = _pendingEvent(task)
    assert marker and [t['callId'] for t in marker['tools']] == ['c1']
    assert marker['notified'] is True
    texts = [e.get('text') or '' for e in task['events']
             if e.get('type') == 'status']
    assert any('未收尾' in s and 'Bash' in s for s in texts), texts
    assert any(kind == 'failure' and '未收尾' in text
               for kind, text in env.emitted), env.emitted
    runner._handleAcpUpdate(task, {'sessionUpdate': 'tool_call_update',
                                   'toolCallId': 'c1', 'status': 'completed',
                                   'title': 'Bash'})
    assert _pendingEvent(task) is None
    texts = [e.get('text') or '' for e in task['events']
             if e.get('type') == 'status']
    assert any('迟到结果' in s for s in texts), texts


def test_node_reported_pending_tools_also_marked(env):
    task = _newTask(env)
    client = ToolClient(task, result={
        'stopReason': 'end_turn',
        'pendingTools': [{'callId': 'n1', 'name': 'Bash',
                          'status': 'in_progress'}]})
    runner._promptOnce(task, client, '第一轮', False)
    marker = _pendingEvent(task)
    assert marker and marker['tools'][0]['callId'] == 'n1'


def test_matched_tool_result_not_marked(env):
    task = _newTask(env)
    client = ToolClient(task, updates=[
        {'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
         'title': 'Bash', 'status': 'in_progress'},
        {'sessionUpdate': 'tool_call_update', 'toolCallId': 'c1',
         'status': 'completed', 'rawOutput': 'ok'},
    ], speak='干完了')
    runner._promptOnce(task, client, '第一轮', False)
    assert _pendingEvent(task) is None
    assert not any(kind == 'failure' and '未收尾' in text
                   for kind, text in env.emitted)
    texts = [e.get('text') or '' for e in task['events']
             if e.get('type') == 'status']
    assert not any('未收尾' in s for s in texts), texts


def test_waiting_pending_marker_enters_command_view(env):
    task = _newTask(env, lead='')
    client = ToolClient(task, updates=[
        {'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
         'title': 'Bash', 'status': 'pending'},
    ])
    runner._promptOnce(task, client, '第一轮', False)
    assert task['status'] == 'waiting'
    rows = [p for p in command_view.overview()['pending']
            if p['kind'] == 'stall' and p.get('taskId') == task['id']]
    assert len(rows) == 1 and 'Bash' in rows[0]['detail']
    runner._handleAcpUpdate(task, {'sessionUpdate': 'tool_call_update',
                                   'toolCallId': 'c1', 'status': 'failed'})
    assert not [p for p in command_view.overview()['pending']
                if p.get('taskId') == task['id'] and p['kind'] == 'stall']


def test_pending_tool_then_empty_turns_wake_and_wedge(env):
    task = _newTask(env)
    first = ToolClient(task, updates=[
        {'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
         'title': 'Bash', 'status': 'pending'},
    ], speak='正在跑命令')
    runner._promptOnce(task, first, '第一轮', False)
    assert task['status'] == 'waiting'
    assert _pendingEvent(task) is not None
    empty = EmptyClient()
    for i in range(4):
        runner._promptOnce(task, empty, '继续 %d' % i, False)
    texts = [e.get('text') or '' for e in task['events']
             if e.get('type') == 'status']
    assert any('自动唤醒' in s for s in texts), texts
    assert any('楔死' in s for s in texts), texts
    assert any(kind == 'failure' and '楔死' in text
               for kind, text in env.emitted), env.emitted
    assert _pendingEvent(task) is not None, '标记保留直到迟到结果/关闭'


def test_prior_lasttext_empty_turn_counts(env):
    task = _newTask(env)
    speak = ToolClient(task, speak='上一轮说过话')
    runner._promptOnce(task, speak, '正常一轮', False)
    assert task['lastTurn']['empty'] is False
    assert task['lastText']
    runner._promptOnce(task, EmptyClient(), '空轮一', False)
    assert task['lastTurn']['empty'] is True
    assert task_turn_guard.emptyStreak(task) == 1


def test_cancelled_nonempty_turn_keeps_streak(env):
    task = _newTask(env)
    runner._promptOnce(task, EmptyClient(), '空一', False)
    assert task_turn_guard.emptyStreak(task) == 1
    cancelled = ToolClient(task, speak='被打断的文本',
                           result={'stopReason': 'cancelled'})
    runner._promptOnce(task, cancelled, '打断', False)
    assert task_turn_guard.emptyStreak(task) == 1
