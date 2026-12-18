# -*- coding: utf-8 -*-
"""节点 ACP 会话层未收尾工具跟踪（反馈 3e620007③）。

session/prompt 返回时本轮仍有 tool_call 未收到 completed/failed → turn_end
带 pendingTools（供 hub 告警/标记）；乱序/流式形状按 callId 正确收尾。
"""
import io
import json
import queue
import time

import pytest


class ScriptedProc:
    """假 kimi acp 进程：每个 session/prompt 消费一段预排 (updates, stopReason)。"""

    def __init__(self, scripts):
        self.q = queue.Queue()
        self.sent = []
        self.scripts = list(scripts)
        self.stdin = self
        self.stdout = self
        self.stderr = io.StringIO()
        self.pid = 4242
        self.closed = False

    def _notify(self, method, params):
        self.q.put(json.dumps({'jsonrpc': '2.0', 'method': method,
                               'params': params}, ensure_ascii=False) + '\n')

    def _reply(self, rid, result):
        self.q.put(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': result},
                              ensure_ascii=False) + '\n')

    def write(self, text):
        line = text.strip()
        if not line:
            return
        self.sent.append(line)
        obj = json.loads(line)
        method = obj.get('method', '')
        rid = obj.get('id')
        if method == 'initialize':
            self._reply(rid, {'protocolVersion': 1, 'agentCapabilities': {},
                              'agentInfo': {'name': 'fake', 'version': '0'}})
        elif method == 'session/new':
            self._reply(rid, {'sessionId': 'sess_tools',
                              'modes': {'available': []}})
        elif method == 'session/set_mode':
            self._reply(rid, {})
        elif method == 'session/prompt':
            updates, stopReason = (self.scripts.pop(0) if self.scripts
                                   else ([], 'end_turn'))
            for update in updates:
                self._notify('session/update',
                             {'sessionId': 'sess_tools', 'update': update})
            self._reply(rid, {'stopReason': stopReason})

    def flush(self):
        pass

    def __iter__(self):
        return self

    def __next__(self):
        while not self.closed:
            try:
                return self.q.get(timeout=0.1)
            except queue.Empty:
                continue
        raise StopIteration

    def poll(self):
        return None

    def terminate(self):
        self.closed = True

    def kill(self):
        self.closed = True

    def wait(self, timeout=None):
        return 0


def _session(monkeypatch, scripts):
    import subprocess
    import agent_node.acp_session as acpMod
    proc = ScriptedProc(scripts)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: proc)
    session = acpMod.AcpSession('sid-tools', cwd='.', mode='',
                                kimi_bin='unused')
    session.start()
    return session, proc


def _waitTurns(session, count, seconds=10):
    deadline = time.time() + seconds
    while time.time() < deadline:
        ends = [e for e in session.ring.since(0) if e['type'] == 'turn_end']
        if len(ends) >= count:
            return ends
        time.sleep(0.05)
    raise AssertionError('等 turn_end 超时: %r' % session.ring.since(0))


def test_turn_end_reports_pending_tool(monkeypatch):
    scripts = [([{'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
                  'title': 'Bash', 'status': 'in_progress'},
                 {'sessionUpdate': 'agent_message_chunk',
                  'content': {'type': 'text', 'text': '跑一下'}}], 'end_turn')]
    session, _proc = _session(monkeypatch, scripts)
    try:
        session.enqueuePrompt('开始')
        ends = _waitTurns(session, 1)
        pending = ends[0].get('pendingTools')
        assert pending == [{'callId': 'c1', 'name': 'Bash',
                            'status': 'in_progress'}], ends[0]
    finally:
        session.stop()


def test_completed_and_failed_tools_not_pending(monkeypatch):
    updates = [
        {'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
         'title': 'Bash', 'status': 'pending'},
        {'sessionUpdate': 'tool_call_update', 'toolCallId': 'c1',
         'status': 'completed'},
        {'sessionUpdate': 'tool_call', 'toolCallId': 'c2',
         'title': 'Edit', 'status': 'in_progress'},
        {'sessionUpdate': 'tool_call_update', 'toolCallId': 'c2',
         'status': 'failed'},
    ]
    session, _proc = _session(monkeypatch, [(updates, 'end_turn')])
    try:
        session.enqueuePrompt('开始')
        ends = _waitTurns(session, 1)
        assert 'pendingTools' not in ends[0], ends[0]
    finally:
        session.stop()


def test_out_of_order_and_streamed_shapes(monkeypatch):
    """终态先到（乱序）后到的 pending 不反算；tool_call_update in_progress
    没有前置 tool_call（流式）也纳入跟踪。"""
    updates = [
        {'sessionUpdate': 'tool_call_update', 'toolCallId': 'c1',
         'status': 'completed'},
        {'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
         'title': 'Bash', 'status': 'pending'},
        {'sessionUpdate': 'tool_call_update', 'toolCallId': 'c2',
         'title': 'Read', 'status': 'in_progress'},
    ]
    session, _proc = _session(monkeypatch, [(updates, 'end_turn')])
    try:
        session.enqueuePrompt('开始')
        ends = _waitTurns(session, 1)
        pending = ends[0].get('pendingTools') or []
        assert [t['callId'] for t in pending] == ['c2'], pending
    finally:
        session.stop()


def test_late_tool_result_after_turn_end(monkeypatch):
    """迟到 tool_call_update completed 清掉节点 in-flight，且下一轮不误报。"""
    scripts = [
        ([{'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
           'title': 'Bash', 'status': 'pending'}], 'end_turn'),
        ([{'sessionUpdate': 'tool_call', 'toolCallId': 'c2',
           'title': 'Read', 'status': 'in_progress'},
          {'sessionUpdate': 'tool_call_update', 'toolCallId': 'c2',
           'status': 'completed'}], 'end_turn'),
    ]
    session, _proc = _session(monkeypatch, scripts)
    try:
        session.enqueuePrompt('第一轮')
        ends = _waitTurns(session, 1)
        assert [t['callId'] for t in ends[0].get('pendingTools') or []] == ['c1']
        session._dispatch({'method': 'session/update', 'params': {'update': {
            'sessionUpdate': 'tool_call_update', 'toolCallId': 'c1',
            'status': 'completed'}}})
        assert session._inflightTools == {}
        session.enqueuePrompt('第二轮')
        ends = _waitTurns(session, 2)
        assert 'pendingTools' not in ends[1], ends[1]
    finally:
        session.stop()
