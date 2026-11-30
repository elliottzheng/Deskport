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
