# -*- coding: utf-8 -*-
"""Dot 联邦 WS 审阅 4 P1 + 2 P2 回归 (2026-12-27, commit 80ddfad)。"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import config
from modules.federation import transport as ft
from modules.federation import update_push as push

WS = {'id': 'xmu', 'name': 'XMU', 'transport': 'ws'}


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    push._repushing.clear()
    yield
    push.waitJobs(timeout=5)


# WS-1 普通建任务离线入队 + 预分配 id 绑定
def test_normal_task_create_offline_queued_with_bound_id():
    seen = {}

    class Reg:
        def call(self, mid, ftype, payload, actor, capability=None,
                 need='read', timeout=30):
            seen.update(ftype=ftype, payload=payload, need=need)
            return {'queued': True, 'id': 'req-abc'}

    code, body = ft.member_call(WS, 'POST', '/api/tasks',
                                {'prompt': 'hi', 'mode': 'default'},
                                registry=Reg())
    assert code == 202 and body['code'] == 'offline_queued'
    assert seen['ftype'] == 'task.create' and seen['need'] == 'write'
    # 调用方先拿到的 task id == 随帧下发、成员建卡将用的 id
    assert body['task']['id'] == seen['payload']['requestedTaskId']
    assert len(body['task']['id']) == 12


def test_member_task_create_passes_requested_id(monkeypatch):
    from modules.federation import member
    from modules import tasks_api
    seen = {}

    def fake_create(data, requested_task_id=''):
        seen.update(data=data, requested=requested_task_id)
        return {'task': {'id': requested_task_id}}, 202

    monkeypatch.setattr(tasks_api, 'createTaskResponse', fake_create)
    out = member._task_create(
        {'prompt': 'hi', 'requestedTaskId': 'a' * 12, 'evil': 1},
        'hub-owner')
    assert out['status'] == 202 and out['task']['id'] == 'a' * 12
    assert seen['requested'] == 'a' * 12 and 'evil' not in seen['data']


def test_other_task_ops_not_queued_as_create():
    seen = {}

    class Reg:
        def call(self, mid, ftype, payload, actor, capability=None,
                 need='read', timeout=30):
            seen['ftype'] = ftype
            return {'error': '成员离线'}

    code, _body = ft.member_call(WS, 'POST', '/api/tasks/t1/message',
                                 {'text': 'x'}, registry=Reg())
    assert seen['ftype'] == 'task.call' and code == 502


# WS-2 健康 done 不被迟到 accepted 覆盖
def test_done_not_overwritten_by_late_accepted():
    push.record(WS, 'pending', 'b2', 'rev2')

    def do_push():
        push.reconcile(WS, {'build': 'b2', 'codeRev': 'rev2',
                            'updateState': 'done'})
        return {'accepted': True}, 202

    _payload, code, row = push.pushWithRetry(WS, do_push, 'b2', 'rev2')
    assert code == 202
    assert row['state'] == 'done' and row['healthOk'] is True


# WS-3 Hub busy 409 不是 deferred
def test_hub_busy_retries_then_accepted():
    calls = []

    def do_push():
        calls.append(1)
        if len(calls) < 3:
            return {'error': '已在推送中', 'status': 'pushing',
                    'hubBusy': True}, 409
        return {'accepted': True}, 202

    _p, code, row = push.pushWithRetry(WS, do_push, 'b3', 'rev3',
                                       delays=(0, 0), sleep=lambda s: None)
    assert code == 202 and row['state'] == 'applying'
    assert len(calls) == 3


def test_hub_busy_exhausted_still_needs_repush(monkeypatch):
    monkeypatch.setattr(push.meta, 'BUILD', 'b3')
    _p, _c, row = push.pushWithRetry(
        WS, lambda: ({'error': '忙', 'status': 'pushing',
                      'hubBusy': True}, 409),
        'b3', 'rev3', delays=(0,), sleep=lambda s: None)
    assert row['state'] == 'pending' and row['deferred'] is False
    assert push.needsRepush(row, {'build': 'b2'}, hubBuild='b3') is True


def test_member_deferred_still_not_repushed(monkeypatch):
    monkeypatch.setattr(push.meta, 'BUILD', 'b3')
    _p, _c, row = push.pushWithRetry(
        WS, lambda: ({'accepted': True, 'deferred': True}, 202), 'b3')
    assert row['state'] == 'pending' and row['deferred'] is True
    assert push.needsRepush(row, {'build': 'b2'}, hubBuild='b3') is False


# WS-4 同键启动窗口去重
def test_start_job_starting_window_dedup(monkeypatch):
    real_thread = threading.Thread
    gate = threading.Event()
    entered = threading.Event()

    class SlowStart(real_thread):
        def start(self):
            entered.set()
            gate.wait(5)
            return super().start()

    monkeypatch.setattr(push.threading, 'Thread', SlowStart)
    results = []
    t = real_thread(target=lambda: results.append(
        push.startJob('dup-key', lambda: None)))
    t.start()
    assert entered.wait(5)
    # 第一个已登记未真正 start 时, 同键第二次必须被拒
    assert push.startJob('dup-key', lambda: None) is False
    assert push.jobRunning('dup-key') is True
    gate.set()
    t.join(5)
    assert results == [True]
    assert push.waitJobs(timeout=5)


# P2-5 summary 与明细 deferred 一致
def test_status_view_summary_deferred_consistent():
    push.record(WS, 'pending', 'b2', deferred=True)
    view = push.statusView([WS])
    assert view['members'][0]['deferred'] is True
    assert view['summary']['deferred'] == 1
    assert view['summary']['pending'] == 0


# P2-6 新目标清旧健康字段
def test_new_target_clears_old_health():
    push.record(WS, 'done', 'b1', healthOk=True, doneAt=123)
    row = push.record(WS, 'offline', 'b2', lastError='成员离线')
    assert row['targetBuild'] == 'b2' and row['healthOk'] is False
    assert row['doneAt'] == 0


# 预验收 WS-1 并发重复投递: 同一预分配 id 并发建卡只建一次
def test_concurrent_duplicate_delivery_creates_once(monkeypatch):
    from modules import tasks_api
    created = []
    guard = threading.Lock()

    def fake_inner(data, start=True, requested_task_id=''):
        with guard:
            if requested_task_id in created:
                return {'task': {'id': requested_task_id},
                        'idempotent': True}, 202
        time.sleep(0.05)          # 拉开检查-落盘窗口, 无串行必双建
        with guard:
            created.append(requested_task_id)
        return {'task': {'id': requested_task_id}}, 202

    monkeypatch.setattr(tasks_api, '_createTaskResponseInner', fake_inner)
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        tasks_api.createTaskResponse({'prompt': 'hi'},
                                     requested_task_id='b' * 12)))
        for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert created == ['b' * 12]
    assert sum(1 for body, _c in results if body.get('idempotent')) == 7
    from modules import task_create_lock
    assert task_create_lock._locks == {}     # 锁表引用计数回收


# 预验收 WS-2 跨目标竞态: 旧目标迟到 accepted 不覆盖新目标 done
def test_stale_target_late_accepted_not_overwrite_new_done():
    def old_push():
        # 旧目标 b2 推送途中, 新目标 b3 已认领并健康确认 done
        push.recordPending([WS], 'b3', 'rev3')
        push.reconcile(WS, {'build': 'b3', 'codeRev': 'rev3',
                            'updateState': 'done'})
        return {'accepted': True}, 202

    _p, _c, row = push.pushWithRetry(WS, old_push, 'b2', 'rev2')
    assert row['targetBuild'] == 'b3' and row['state'] == 'done'
    assert row['healthOk'] is True


def test_stale_target_retry_loop_stops_after_supersede():
    calls = []

    def old_push():
        calls.append(1)
        if len(calls) == 1:
            push.recordPending([WS], 'b3', 'rev3')   # 新目标认领
        return {'error': '忙', 'status': 'pushing', 'hubBusy': True}, 409

    _p, _c, row = push.pushWithRetry(WS, old_push, 'b2', 'rev2',
                                     delays=(0,), sleep=lambda s: None)
    assert len(calls) == 1        # 被取代后不再重试旧包
    assert row['targetBuild'] == 'b3' and row['state'] == 'pending'


# Dot 复验 P1: backoff sleep 期间新目标认领, 醒来不得再 doPush 旧包
def test_stale_target_no_push_after_backoff_supersede():
    calls, sleeps = [], []

    def old_push():
        calls.append(1)
        return {'error': '成员不可达'}, 502     # 可重试, 进退避

    def sleep_then_supersede(delay):
        sleeps.append(delay)
        push.recordPending([WS], 'b3', 'rev3')   # 退避期间新目标认领

    _p, _c, row = push.pushWithRetry(
        WS, old_push, 'b2', 'rev2', delays=(5,),
        sleep=sleep_then_supersede)
    assert sleeps == [5]
    assert len(calls) == 1        # backoff 后旧代次不再推送
    assert row['targetBuild'] == 'b3' and row['state'] == 'pending'


def test_reconcile_old_report_not_mark_new_target_done(monkeypatch):
    push.recordPending([WS], 'b2', 'rev2')
    real_get = push.get
    swapped = []

    def get_then_swap(mid):
        row = real_get(mid)
        if not swapped:           # 读到 b2 后、写回前新目标 b3 认领
            swapped.append(1)
            push.recordPending([WS], 'b3', 'rev3')
        return row

    monkeypatch.setattr(push, 'get', get_then_swap)
    row = push.reconcile(WS, {'build': 'b2', 'codeRev': 'rev2',
                              'updateState': 'done'})
    assert row['targetBuild'] == 'b3' and row['state'] == 'pending'
