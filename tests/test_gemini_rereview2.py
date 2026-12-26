# -*- coding: utf-8 -*-
"""Gemini 二次复审第一优先级: hubPush pending 时机/任务键、看板状态
对齐、离线队列 ack 热路径、低项 (summarize pending/票据尾项/terminal)。"""
import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from flask import Flask

import config
from modules.federation import (core as federation, update as fed_update,
                                update_board as fed_update_board,
                                update_push as push)
from modules.federation.queue import OfflineQueue
from modules.federation.ws import direct_ticket_allows
from modules.federation import ws_hub as federation_ws_hub
from modules.federation.ws_hub import HubRegistry, MemberConnection


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    monkeypatch.setattr(fed_update.meta, 'BUILD', 'b2')
    monkeypatch.setattr(fed_update.meta, 'CODEREV', 'rev2')
    monkeypatch.setattr(fed_update.update_notes, 'currentSummary',
                        lambda: {'title': 't', 'urgency': 'normal'})
    yield


M1 = {'id': 'm1', 'name': 'M1', 'transport': 'ws'}
M2 = {'id': 'm2', 'name': 'M2', 'transport': 'ws'}


def _client(monkeypatch, started=True):
    jobs = []

    def fake_start(key, fn):
        jobs.append((key, fn))
        return started
    monkeypatch.setattr(push, 'startJob', fake_start)
    monkeypatch.setattr(federation, 'findRemote',
                        lambda mid: {'m1': M1, 'm2': M2}.get(mid))
    monkeypatch.setattr(federation, 'remotes', lambda: [M1, M2])
    app = Flask(__name__)
    app.register_blueprint(fed_update.blueprint)
    return app.test_client(), jobs


def test_hub_push_already_running_never_overwrites(monkeypatch):
    # 已 done 的成员重复触发且任务已在跑: 落盘状态绝不被打回 pending
    push.record(M1, 'done', 'b2', 'rev2', attempts=1, healthOk=True)
    c, jobs = _client(monkeypatch, started=False)
    r = c.post('/api/settings/federation/update-remote', json={'id': 'm1'})
    assert r.status_code == 202 and r.get_json()['alreadyRunning'] is True
    row = push.get('m1')
    assert row['state'] == 'done' and row['attempts'] == 1
    # applying/failed 同理
    for state in ('applying', 'failed'):
        push.record(M1, state, 'b2', 'rev2', attempts=2, lastError='x')
        c.post('/api/settings/federation/update-remote', json={'id': 'm1'})
        assert push.get('m1')['state'] == state


def test_hub_push_pending_written_inside_job(monkeypatch):
    push.record(M1, 'done', 'b1', 'rev1', attempts=1)
    c, jobs = _client(monkeypatch, started=True)
    monkeypatch.setattr(fed_update, '_bundleBytes',
                        lambda: ('/tmp/b.zip', 'b2', 'sha'))
    monkeypatch.setattr(fed_update, '_pushRemoteWs',
                        lambda *a: ({'accepted': True}, 202))
    r = c.post('/api/settings/federation/update-remote', json={'id': 'm1'})
    assert r.get_json()['alreadyRunning'] is False
    assert push.get('m1')['state'] == 'done'   # fn 未跑前不写 pending
    jobs[0][1]()                                # 后台任务真启动
    row = push.get('m1')
    assert row['state'] == 'applying' and row['targetBuild'] == 'b2'


def test_hub_push_all_subset_keys_do_not_swallow(monkeypatch):
    c, jobs = _client(monkeypatch, started=True)
    monkeypatch.setattr(fed_update, '_bundleBytes',
                        lambda: ('/tmp/b.zip', 'b2', 'sha'))
    monkeypatch.setattr(fed_update, '_pushRemoteWs',
                        lambda r, *a: ({'accepted': True}, 202))
    push.record(M2, 'done', 'b1', 'rev1', attempts=1)
    c.post('/api/settings/federation/update-all', json={'ids': ['m1']})
    c.post('/api/settings/federation/update-all', json={'ids': ['m2']})
    c.post('/api/settings/federation/update-all', json={'ids': ['m1']})
    keys = [k for k, _fn in jobs]
    assert keys[0] != keys[1] and keys[0] == keys[2]   # 子集哈希键
    assert all(k.startswith('all:') for k in keys)
    assert push.get('m2')['state'] == 'done'   # fn 未跑不覆写
    jobs[1][1]()                               # m2 的任务真能跑, 不被吞
    assert push.get('m2')['state'] == 'applying'


def test_record_pending_keeps_applying_same_target():
    push.record(M1, 'applying', 'b2', 'rev2', attempts=1)
    push.recordPending([M1], 'b2', 'rev2')
    assert push.get('m1')['state'] == 'applying'
    push.recordPending([M1], 'b3', 'rev3')     # 新目标照常 pending
    assert push.get('m1')['state'] == 'pending'


def _ws_conn(hello):
    conn = MemberConnection('m1', 'M1', {'capabilities': {'update': True}},
                            lambda frame: None)
    conn.report['hello'] = hello
    conn.last_seen = time.time()
    return conn


def _ws_info(monkeypatch, hello, push_state, target='b2'):
    if push_state:
        push.record(M1, push_state, target, 'rev2', lastError='boom')
    conn = _ws_conn(hello)
    monkeypatch.setattr(federation_ws_hub, 'registry',
                        lambda: types.SimpleNamespace(
                            connections={'m1': conn}))
    info, _why = fed_update_board.wsMemberInfo(M1)
    return info


def test_ws_member_info_failed_offline_not_running(monkeypatch):
    info = _ws_info(monkeypatch, {'build': 'b1'}, 'failed')
    assert info['status']['state'] == 'failed'
    assert info['status']['message'] == 'boom'
    info = _ws_info(monkeypatch, {'build': 'b1'}, 'offline')
    assert info['status']['state'] == 'offline'


def test_ws_member_info_old_hello_done_needs_target_build(monkeypatch):
    # 新推送 pending + 旧 hello done (build 还在 b1): 不报完成
    info = _ws_info(monkeypatch, {'build': 'b1', 'updateState': 'done'},
                    'pending')
    assert info['status']['state'] == 'running'
    assert info['targetBuild'] == 'b2'
    # build 已到目标: done 属实
    info = _ws_info(monkeypatch, {'build': 'b2', 'updateState': 'done'},
                    'applying')
    assert info['status']['state'] == 'done'
    # 进行中推送 + 旧 hello failed: 不提前报失败
    info = _ws_info(monkeypatch, {'build': 'b1', 'updateState': 'failed'},
                    'applying')
    assert info['status']['state'] == 'running'


def test_align_pull_row_old_done_and_failed():
    push.record({'id': 'p1', 'name': 'P1'}, 'pending', 'b2', 'rev2')
    row = {'build': 'b1', 'status': {'state': 'done', 'build': 'b1'}}
    fed_update_board.alignPullRow(row, {'id': 'p1'})
    assert row['status']['state'] == 'running'
    assert row['pushState'] == 'pending' and row['targetBuild'] == 'b2'
    push.record({'id': 'p1', 'name': 'P1'}, 'failed', 'b2', 'rev2',
                lastError='成员未开启联邦更新')
    row = {'build': 'b1', 'status': {'state': 'done', 'build': 'b1'}}
    fed_update_board.alignPullRow(row, {'id': 'p1'})
    assert row['status']['state'] == 'failed'
    # build 已到目标的 done 保留
    push.record({'id': 'p1', 'name': 'P1'}, 'done', 'b2', 'rev2')
    row = {'build': 'b2', 'status': {'state': 'applied', 'build': 'b2'}}
    fed_update_board.alignPullRow(row, {'id': 'p1'})
    assert row['status']['state'] == 'applied'


def test_offline_queue_ack_hot_path_no_disk_read(tmp_path):
    queue = OfflineQueue(str(tmp_path / 'q.json'))
    assert queue.enqueue('m1', time.time() + 60,
                         {'id': 'req-1', 'type': 'task.create'})
    loads = []
    orig_load = queue._load
    queue._load = lambda: (loads.append(1), orig_load())[1]
    # 在线 RPC 回包 (未命中待ACK): 不读盘
    assert queue.ack('m1', 'req-online') is False
    assert queue.ack('m1', 'req-online-2') is False
    assert loads == []
    # 命中待ACK: 出队落盘, 新实例读盘确认已清
    assert queue.ack('m1', 'req-1') is True
    assert OfflineQueue(str(tmp_path / 'q.json')).items('m1') == []
    # 冷缓存 ack 未知 id: 只读一次盘建索引, 之后不再读
    cold = OfflineQueue(str(tmp_path / 'q.json'))
    cold_loads = []
    cold_orig = cold._load
    cold._load = lambda: (cold_loads.append(1), cold_orig())[1]
    assert cold.ack('m1', 'nope') is False
    assert cold.ack('m1', 'nope2') is False
    assert len(cold_loads) == 1


def test_handle_frame_prefers_pending_over_queue_ack(tmp_path):
    queue = OfflineQueue(str(tmp_path / 'q.json'))
    queue.enqueue('m1', time.time() + 60,
                  {'id': 'req-queued', 'type': 'task.create'})
    reg = HubRegistry(lambda mid: b'x' * 32, queue=queue)
    acks = []
    orig_ack = queue.ack
    queue.ack = lambda mid, fid: (acks.append(fid), orig_ack(mid, fid))[1]
    conn = _ws_conn({})
    conn.queue = queue.items('m1')
    event, box = threading.Event(), []
    conn.pending['req-online'] = (event, box)
    # 在线 RPC 回包: 唤醒 pending, 不碰离线队列 ack
    reg.handle_frame(conn, {'type': 'result', 'replyTo': 'req-online',
                            'payload': {'ok': True}})
    assert event.is_set() and acks == []
    assert len(queue.items('m1')) == 1
    # 离线指令 ACK: 出队落盘
    reg.handle_frame(conn, {'type': 'result', 'replyTo': 'req-queued',
                            'payload': {'ok': True}})
    assert acks == ['req-queued'] and queue.items('m1') == []
    assert conn.queue == []


def test_summarize_pending_not_deferred():
    s = push.summarize([{'state': 'pending', 'ok': False}], [])
    assert s['pending'] == 1 and s['deferred'] == 0
    s = push.summarize([{'state': 'pending', 'deferred': True}], [])
    assert s['pending'] == 0 and s['deferred'] == 1


def test_ticket_lead_method_and_need():
    # GET /api/agent/lead 只读自查: read/write 票据放行
    assert direct_ticket_allows('read', 'GET', '/api/agent/lead')[0]
    assert direct_ticket_allows('write', 'GET', '/api/agent/lead')[0]
    # POST 自助注册: 仍只有 full-scope
    ok, _why, need = direct_ticket_allows('write', 'POST', '/api/agent/lead')
    assert not ok and need == 'full-scope'
    # read 打业务写端点: need=write (不是 full-scope)
    ok, _why, need = direct_ticket_allows('read', 'POST', '/api/agent/ssh/exec')
    assert not ok and need == 'write'
    ok, _why, need = direct_ticket_allows(
        'read', 'GET', '/api/agent/federation/invite')
    assert not ok and need == 'full-scope'


def test_refresh_once_missing_terminal_key(monkeypatch):
    # pull 成员条目缺 terminal 键不再 KeyError (后台线程警告)
    monkeypatch.setattr(federation, 'remotes', lambda: [
        {'id': 'p1', 'transport': 'pull', 'base': 'http://x', 'apps': []}])
    monkeypatch.setattr(federation, '_syncDiscovered', lambda: None)
    federation.refreshOnce()   # 不抛即过
