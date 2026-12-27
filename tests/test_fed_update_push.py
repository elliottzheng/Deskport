# -*- coding: utf-8 -*-
"""更新推送可靠性: 状态落盘/重试退避/离线补推/健康对账/汇总分类。"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import config
from modules.federation import update_push as push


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
    assert push.classify({'member': {'error': '上一轮'}}, 409)[:2] == ('pending', True)
    assert push.classify({'error': '忙', 'status': 'pushing',
                          'hubBusy': True}, 409) == \
        ('pending', False, '忙', True)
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
    assert summary == {'total': 4, 'done': 0, 'applying': 1, 'pending': 0,
                       'deferred': 1, 'offline': 2, 'failed': 0,
                       'skipped': 0, 'unknown': 0, 'ok': True}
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
    from modules.federation.ws import hello_signed_bytes
    base = {'challenge': 'c', 'memberId': 'xmu', 'name': 'XMU', 'ts': 1,
            'scope': {}, 'protocol': 1}
    # 旧成员无 report: 签名材料不含 report, 新 Hub 验签兼容
    assert b'report' not in hello_signed_bytes(base)
    with_report = dict(base, report={'build': 'b2'})
    assert b'b2' in hello_signed_bytes(with_report)


def test_summarize_done_and_unknown_not_failed_or_offline():
    """Gemini 回归 1: done 曾被误算 failed 使 summary.ok=False;
    从未推送的 unknown 曾被误算 offline。"""
    s = push.summarize([{'state': 'done', 'ok': True}], [])
    assert s['done'] == 1 and s['failed'] == 0 and s['ok'] is True
    s = push.summarize([{'state': 'unknown'}, {'state': 'done'}],
                       [{'code': 'unknown'}])
    assert s['unknown'] == 2 and s['offline'] == 0 and s['ok'] is True
    push.record(WS, 'done', 'b2', healthOk=True)
    view = push.statusView([WS, PULL])
    assert view['summary']['done'] == 1
    assert view['summary']['unknown'] == 1
    assert view['summary']['offline'] == 0 and view['summary']['ok'] is True


def test_start_job_async_immediate_and_no_duplicate():
    """Gemini 回归 4: 退避重试在后台线程跑, startJob 立即返回;
    同 key 重复启动被拒, waitJobs 等收尾。"""
    import threading
    gate = threading.Event()
    started = time.time()
    assert push.startJob('t-async', lambda: gate.wait(5)) is True
    assert time.time() - started < 1          # 不堵调用线程等任务完成
    assert push.jobRunning('t-async')
    assert push.startJob('t-async', lambda: None) is False
    gate.set()
    assert push.waitJobs(timeout=5)
    assert not push.jobRunning('t-async')
    assert push.jobResult('t-async')['ok'] is True


def test_register_no_duplicate_on_connect_hook():
    """Gemini 回归 5: 多次 create_app/register 不重复挂 _repushOnOnline。"""
    from flask import Flask
    from modules.federation import update as fed_update
    from modules.federation.ws_hub import registry
    reg = registry()
    before = reg.on_connect.count(fed_update._repushOnOnline)
    fed_update.register(Flask('t1'))
    fed_update.register(Flask('t2'))
    assert reg.on_connect.count(fed_update._repushOnOnline) == max(before, 1)
