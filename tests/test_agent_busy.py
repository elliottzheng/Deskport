# -*- coding: utf-8 -*-
"""BusyPromptMixin 的回合结束确认（反馈 2122234d）：幽灵回合残响不放行。

形态：节点上旧回合还在跑（交接/续接时接管的 busy worker），它的结束事件
晚到 → hub 把在跑的长回合误判为结束 → 静默判定、追发 submit_result、
旧回合审批被判孤儿自动拒。修法：回合结束事件落地后向节点确认"真的没在
跑"；轮询查询失败（网络抖动）按"未知"继续等，不当成结束。
"""
import threading

import pytest

from modules import agent_busy


class _Client(agent_busy.BusyPromptMixin):
    """最小宿主：_nodeRequest 按计划单播放 responses/抛异常。"""

    def __init__(self, plan):
        self.node_sid = 'sn1'
        self.plan = list(plan)
        self.queries = 0
        self._turnEvent = threading.Event()
        self._stopReason = 'end_turn'
        self._closed = False
        self._cancelAsked = False
        self.exit_code = None
        self.prompt_timeout = 1800
        self.on_status = lambda text: None

    def _nodeRequest(self, method, path, payload=None, timeout=30):
        self.queries += 1
        item = self.plan.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


# ---------------------------------------------------------------- 三态查询

def test_query_running_three_state():
    assert _Client([(200, {'session': {'running': True}})])._queryRunning() is True
    assert _Client([(200, {'session': {'running': False}})])._queryRunning() is False
    assert _Client([OSError('boom')])._queryRunning() is None
    assert _Client([(500, {})])._queryRunning() is None


def test_session_running_failure_still_reports_false():
    """sessionRunning 对外语义不变：查询失败按不在跑（走定时重试）。"""
    assert _Client([OSError('boom')]).sessionRunning() is False
    assert _Client([(200, {'session': {'running': True}})]).sessionRunning() is True


# ---------------------------------------------------------------- 结束确认

def test_await_turn_ignores_turn_end_while_node_running():
    """节点还在跑：turn_end 是旧回合残响，不能收轮（确认满次数才放行，
    而计划里前两次都 True、第三次才 False——模拟旧回合真正结束）。"""
    c = _Client([(200, {'session': {'running': True}})] * 2
                + [(200, {'session': {'running': False}})])
    c._turnEvent.set()
    out = c.awaitTurn(30)
    assert out == {'stopReason': 'end_turn'}
    assert c.queries == 3


def test_await_turn_trusts_event_when_query_fails():
    """查询失败不阻塞：网络抖动按事件信任（退回旧行为），不当成挂在跑。"""
    c = _Client([OSError('boom')])
    c._turnEvent.set()
    assert c.awaitTurn(30) == {'stopReason': 'end_turn'}
    assert c.queries == 1


def test_await_turn_times_out_with_deadline():
    c = _Client([])
    with pytest.raises(RuntimeError):
        c.awaitTurn(0.3)


def test_wait_old_turn_end_treats_query_failure_as_unknown():
    """轮询查询失败/非 200 不当成旧回合结束：继续等，直到节点明确说
    没在跑（计划：异常 → 500 → running=False）。"""
    c = _Client([OSError('boom'), (500, {}),
                 (200, {'session': {'running': False}})])
    t = threading.Thread(target=c.waitOldTurnEnd, daemon=True)
    t.start()
    t.join(30)
    assert not t.is_alive(), '查询失败不能当成旧回合结束'
    assert c.queries == 3


# ---------------------------------------------------------------- 410 自动接续

class _BusyHost(agent_busy.BusyPromptMixin):
    """promptWhenBusy 遇 410 自动接续的最小宿主（反馈 3e620007②）。"""

    def __init__(self, post_plan):
        self.node_sid = 'n1'
        self.session_id = 'k1'
        self.post_plan = list(post_plan)
        self.posts = []
        self.reattaches = 0
        self._turnEvent = threading.Event()
        self._stopReason = 'end_turn'
        self._closed = False
        self._cancelAsked = False
        self.exit_code = None
        self.prompt_timeout = 5
        self.on_status = lambda text: None

    def _nodeRequest(self, method, path, payload=None, timeout=30):
        return 200, {'session': {'running': True}}

    def postPrompt(self, text):
        self.posts.append((self.node_sid, text))
        status, data = self.post_plan.pop(0)
        if status == 202:
            self._turnEvent.set()
        return status, data

    def _ensureLive(self):
        self.reattaches += 1
        self.node_sid = 'n%d' % (self.reattaches + 1)

    def awaitTurn(self, timeout):
        return {'stopReason': 'end_turn'}


def test_prompt_when_busy_reattaches_on_410():
    """promptWhenBusy 重投遇 410：自动 session/load 接续一次并重投本轮。"""
    c = _BusyHost([(410, {'error': '进程已回收'}),
                   (202, {'accepted': True})])
    c._turnEvent.set()
    assert c.promptWhenBusy('续聊', 5) == {'stopReason': 'end_turn'}
    assert c.reattaches == 1
    assert c.posts == [('n1', '续聊'), ('n2', '续聊')]


def test_prompt_when_busy_second_410_raises_after_one_reattach():
    """二次 410（自动接续后仍回收）才抛明确错误，且只自动接续一次。"""
    c = _BusyHost([(410, {'error': '进程已回收'}),
                   (410, {'error': '仍回收'})])
    c._turnEvent.set()
    with pytest.raises(RuntimeError) as ei:
        c.promptWhenBusy('续聊', 5)
    msg = str(ei.value)
    assert c.reattaches == 1
    assert '410' in msg and '自动接续后仍不可用' in msg
    assert len(c.posts) == 2


def test_prompt_when_busy_stops_when_cancelled_during_reattach():
    """cancel/close 在接续期间置位：不再重投，立刻返回。"""
    c = _BusyHost([(410, {'error': '进程已回收'})])
    c._turnEvent.set()

    def stopLive():
        c.reattaches += 1
        c.node_sid = 'n2'
        c._cancelAsked = True
    c._ensureLive = stopLive
    assert c.promptWhenBusy('续聊', 5) == {'stopReason': ''}
    assert len(c.posts) == 1


def test_prompt_when_busy_410_reattach_clears_pending_tools():
    """410 接续重投前清空残留的 pendingTools（合并 main 后保真）。"""
    c = _BusyHost([(410, {'error': '进程已回收'}),
                   (202, {'accepted': True})])
    c._turnEvent.set()
    seen = []
    orig = c.postPrompt

    def post(text):
        seen.append(list(getattr(c, '_pendingTools', []) or []))
        out = orig(text)
        if out[0] == 410:
            c._pendingTools = ['late-tool']
        return out

    c.postPrompt = post
    assert c.promptWhenBusy('续聊', 5) == {'stopReason': 'end_turn'}
    assert seen == [[], []]
