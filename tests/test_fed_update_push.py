# -*- coding: utf-8 -*-
"""更新推送可靠性: 状态落盘/重试退避/离线补推/健康对账/汇总分类。"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import config
from modules import fed_update_push as push


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    push._repushing.clear()
    yield


WS = {'id': 'xmu', 'name': 'XMU', 'transport': 'ws'}
PULL = {'id': 'i7', 'name': 'i7', 'transport': 'pull', 'base': 'http://x',
        'token': 't'}


def test_classify():
    assert push.classify({'accepted': True}, 202)[0] == 'applying'
    assert push.classify({'accepted': True, 'deferred': True}, 202)[:2] == \
        ('pending', True)
    assert push.classify({'code': 'offline'}, 502)[0] == 'offline'
    assert push.classify({'error': '上一轮'}, 409)[:2] == ('pending', True)
    assert push.classify({'error': 'x'}, 502) == ('failed', False, 'x', True)
    assert push.classify({'error': '未开启'}, 403)[3] is False


def test_retry_backoff_then_success():
    calls, sleeps = [], []

    def do_push():
        calls.append(1)
        if len(calls) < 3:
            return {'error': '成员不可达'}, 502
        return {'accepted': True}, 202

    payload, code, row = push.pushWithRetry(
        WS, do_push, 'b2', 'rev2', delays=(5, 15, 45),
        sleep=sleeps.append)
    assert (code, row['state'], row['attempts']) == (202, 'applying', 3)
    assert sleeps == [5, 15]                      # 间隔递增
    assert push.get('xmu')['targetBuild'] == 'b2'  # 落盘可查


def test_retry_exhausted_and_permanent_not_retried():
    calls = []
    _, _, row = push.pushWithRetry(
        WS, lambda: (calls.append(1), ({'error': '超时'}, 504))[1],
        'b2', delays=(0, 0), sleep=lambda s: None)
    assert len(calls) == 3 and row['state'] == 'failed'
    assert row['lastError'] == '超时'
    calls.clear()
    _, _, row = push.pushWithRetry(
        WS, lambda: (calls.append(1), ({'error': '未开启'}, 403))[1],
        'b2', sleep=lambda s: None)
    assert len(calls) == 1 and row['attempts'] == 1


def test_offline_recorded_not_retried():
    calls = []
    _, _, row = push.pushWithRetry(
        WS, lambda: (calls.append(1), ({'code': 'offline'}, 502))[1], 'b2')
    assert len(calls) == 1 and row['state'] == 'offline'


def test_reconcile_done_and_rollback(monkeypatch):
    monkeypatch.setattr(push.meta, 'BUILD', 'b2')
    push.record(WS, 'applying', 'b2', 'rev2')
    row = push.reconcile(WS, {'build': 'b2', 'codeRev': 'rev2',
                              'updateState': 'done'})
    assert row['state'] == 'done' and row['healthOk'] is True
    assert row['currentBuild'] == 'b2'
    push.record(WS, 'applying', 'b3', 'rev3')
    row = push.reconcile(WS, {'build': 'b2', 'updateState': 'rolled-back',
                              'message': '健康检查失败已回滚'})
    assert row['state'] == 'failed' and '回滚' in row['lastError']


def test_online_repush_offline_member(monkeypatch):
    monkeypatch.setattr(push.meta, 'BUILD', 'b2')
    push.record(WS, 'offline', 'b2', 'rev2', lastError='成员离线')
    pushed = []
    action = push.onMemberOnline(WS, {'build': 'b1'},
                                 lambda r: pushed.append(r['id']))
    assert action == 'repushing'
    deadline = time.time() + 5
    while not pushed and time.time() < deadline:
        time.sleep(0.02)
    assert pushed == ['xmu']


def test_no_repush_when_done_deferred_or_stale_target(monkeypatch):
    monkeypatch.setattr(push.meta, 'BUILD', 'b2')
    push.record(WS, 'done', 'b2')
    assert push.onMemberOnline(WS, {'build': 'b2'}, lambda r: 1) == 'reconciled'
    push.record(WS, 'pending', 'b2', deferred=True)
    assert push.needsRepush(push.get('xmu'), {'build': 'b1'}) is False
    push.record(WS, 'offline', 'b-old')
    assert push.needsRepush(push.get('xmu'), {'build': 'b1'}) is False


def test_push_all_summary(monkeypatch):
    monkeypatch.setattr(push, 'RETRY_DELAYS', (0, 0))
    remotes = [WS, PULL, {'id': 'lap', 'name': 'LAP', 'transport': 'ws'},
               {'id': 'off', 'name': 'OFF', 'transport': 'pull'}]

    def push_ws(r):
        return ({'accepted': True, 'deferred': True}, 202) if r['id'] == 'xmu' \
            else ({'code': 'offline'}, 502)

    def member_info(r):
        if r['id'] == 'off':
            return None, '成员不可达'
        return {'enabled': True, 'build': 'b1'}, ''

    results, skipped, summary = push.pushAll(
        remotes, 'b2', 'rev2', push_ws,
        lambda r: ({'member': {'accepted': True}}, 202), member_info)
    assert summary == {'total': 4, 'applying': 1, 'deferred': 1,
                       'offline': 2, 'failed': 0, 'skipped': 0, 'ok': True}
    assert push.get('lap')['state'] == 'offline'
    assert push.get('i7')['currentBuild'] == 'b1'


def test_status_view(monkeypatch):
    push.record(WS, 'applying', 'b2', attempts=2)
    view = push.statusView([WS, PULL])
    by_id = {m['id']: m for m in view['members']}
    assert by_id['xmu']['state'] == 'applying'
    assert by_id['xmu']['targetBuild'] == 'b2'
    assert by_id['i7']['state'] == 'unknown'


def test_hello_report_signed_and_compat():
    from modules.federation_ws import hello_signed_bytes
    base = {'challenge': 'c', 'memberId': 'xmu', 'name': 'XMU', 'ts': 1,
            'scope': {}, 'protocol': 1}
    # 旧成员无 report: 签名材料不含 report, 新 Hub 验签兼容
    assert b'report' not in hello_signed_bytes(base)
    with_report = dict(base, report={'build': 'b2'})
    assert b'b2' in hello_signed_bytes(with_report)
