# -*- coding: utf-8 -*-
"""Gemini 复审第三批: WS 离线队列鉴权/持久化/ACK、pong 超时断连、
update-all 有界并发。"""
import threading
import time

import config
from modules import federation_crypto as fc
from modules import fed_update_push as push
from modules.federation_client import FederationClient
from modules.federation_queue import OfflineQueue
from modules.federation_ws import (HubRegistry, hello_signed_bytes,
                                   load_identity, normalize_scope, sign_frame)


def _reg(tmp_path, seed, scope=None):
    queue = OfflineQueue(str(tmp_path / 'q.json'))
    reg = HubRegistry(
        lambda mid: fc.public_from_seed(seed) if mid == 'm1' else None,
        queue=queue)
    return reg, queue


def _hello(reg, seed, send, scope=None):
    payload = {'memberId': 'm1', 'name': 'M1',
               'challenge': reg.issue_challenge(), 'ts': int(time.time()),
               'scope': scope, 'protocol': 1}
    payload['signature'] = fc.b64u(fc.sign(seed, hello_signed_bytes(payload)))
    conn, why = reg.handle_hello(
        {'id': 'h', 'type': 'hello', 'payload': payload}, send)
    assert conn is not None, why
    return conn


def test_offline_queue_auth_and_registered_only(tmp_path):
    seed, _ = fc.generate_keypair()
    reg, queue = _reg(tmp_path, seed)
    # 未登记: 403 不入队、不建幽灵连接
    out = reg.call('ghost', 'task.create', {}, 'lead:1')
    assert out['code'] == 403 and 'ghost' not in reg.connections
    assert queue.items('ghost') == []
    # 已登记未连接过: 按缺省 scope 鉴权, lead 可入队且落盘
    out = reg.call('m1', 'task.create', {'prompt': 'x'}, 'lead:1')
    assert out['queued'] and len(queue.items('m1')) == 1
    # 未知 actor 前缀 fail-closed: 入队前 check_command 拒绝
    out = reg.call('m1', 'task.create', {}, 'stranger:1')
    assert out['code'] == 403 and len(queue.items('m1')) == 1


def test_offline_queue_scope_cap_from_last_hello(tmp_path):
    seed, _ = fc.generate_keypair()
    reg, queue = _reg(tmp_path, seed)
    scope = {'capabilities': {'tasks': 'read'},
             'actors': {'lead:ro': 'read'}}
    conn = _hello(reg, seed, lambda f: None, scope=scope)
    reg.connection_lost(conn)
    # 成员只共享 tasks read: 离线 task.create (write) 入队前拒绝
    out = reg.call('m1', 'task.create', {}, 'lead:1', 'tasks', 'write')
    assert out['code'] == 403 and queue.items('m1') == []


def test_offline_queue_persist_ack_and_resend(tmp_path):
    seed, _ = fc.generate_keypair()
    reg, queue = _reg(tmp_path, seed)
    out = reg.call('m1', 'task.create', {'prompt': 'x'}, 'lead:1')
    frame_id = out['id']
    # Hub 重启 (新 registry 同队列文件): hello 下发落盘指令
    reg2, queue2 = _reg(tmp_path, seed)
    sent = []
    conn = _hello(reg2, seed, sent.append)
    assert [f['id'] for f in sent if f.get('type') == 'task.create'] == \
        [frame_id]
    assert len(queue2.items('m1')) == 1       # 未 ACK 不出队
    # 断连未 ACK: 重连重发 (at-least-once)
    reg2.connection_lost(conn)
    sent.clear()
    conn = _hello(reg2, seed, sent.append)
    assert [f['id'] for f in sent if f.get('type') == 'task.create'] == \
        [frame_id]
    # 成员 result 帧 ACK: 出队落盘, 再重连不再发
    reg2.handle_frame(conn, {'type': 'task.create.result',
                             'replyTo': frame_id,
                             'payload': {'taskId': 't1'}})
    assert queue2.items('m1') == [] and conn.queue == []
    reg2.connection_lost(conn)
    sent.clear()
    _hello(reg2, seed, sent.append)
    assert not [f for f in sent if f.get('type') == 'task.create']


def test_disconnect_clears_persisted_queue_and_purge_actor(tmp_path):
    seed, _ = fc.generate_keypair()
    reg, queue = _reg(tmp_path, seed)
    reg.call('m1', 'task.create', {}, 'lead:1')
    reg.call('m1', 'task.create', {}, 'lead:2')
    reg.purge_queued_actor('lead:1')
    assert [f['actor'] for _e, f in queue.items('m1')] == ['lead:2']
    assert reg.disconnect('m1') is False      # 无活连接
    assert queue.items('m1') == []            # 落盘队列已清


def test_client_pong_timeout_closes_ws():
    closed = []
    sent = []

    class FakeWs:
        def send(self, text):
            sent.append(text)

        def close(self):
            closed.append(True)

    client = FederationClient('http://hub:6789', 'm1', 'M1',
                              pinned_public=load_identity()['public'])
    client.heartbeat_sec = 0.02
    client.pong_timeout_sec = 0.05
    ws = FakeWs()
    client._ws = ws
    thread = threading.Thread(target=client._heartbeat, args=(ws,),
                              daemon=True)
    thread.start()
    thread.join(timeout=3)
    assert not thread.is_alive(), 'pong 超时未断连'
    assert closed == [True] and sent           # 先 ping 后超时关连接
    client.stop()


def test_client_pong_clears_ping_timer():
    client = FederationClient('http://hub:6789', 'm1', 'M1',
                              pinned_public=load_identity()['public'])
    client._ping_sent_at = time.time() - 999
    assert client.handle_frame(sign_frame({'type': 'pong'})) is None
    assert client._ping_sent_at == 0.0


def test_push_all_bounded_concurrency_and_order(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    monkeypatch.setattr(push, 'RETRY_DELAYS', (0, 0))
    remotes = [{'id': 'm%d' % i, 'name': 'M%d' % i, 'transport': 'ws'}
               for i in range(6)]
    lock = threading.Lock()
    state = {'cur': 0, 'max': 0}

    def push_ws(remote):
        with lock:
            state['cur'] += 1
            state['max'] = max(state['max'], state['cur'])
        time.sleep(0.1)
        with lock:
            state['cur'] -= 1
        return {'accepted': True}, 202

    started = time.time()
    results, skipped, summary = push.pushAll(
        remotes, 'b2', 'rev2', push_ws, lambda r: ({}, 500),
        lambda r: ({'enabled': True}, ''), workers=2)
    elapsed = time.time() - started
    assert state['max'] == 2                   # 并发有界且真并发
    assert elapsed < 0.55                      # 串行需 0.6s+
    assert [r['id'] for r in results] == [r['id'] for r in remotes]
    assert skipped == [] and summary['applying'] == 6 and summary['ok']
