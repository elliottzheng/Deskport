# -*- coding: utf-8 -*-
"""Gemini 复审 P0-3/P0-4 回归。

P0-3: FederationClient 耗时 handler 线程池异步回包不堵 recv;
      _mirrorLoop 无事件退避 sleep 不忙轮询。
P0-4: fed_update r.text / hubPush+hubStatus WS 分支;
      federation wsUpstreamFor https 切片; hub 断连/顶替唤醒 pending。
"""
import json
import queue
import threading
import time

import config
from modules.federation import update as fed_update, core as federation
from modules.federation import crypto as fc
from modules.federation.client import FederationClient
from modules.federation.ws import (HubRegistry, hello_signed_bytes,
                                   load_identity, sign_frame)
from modules.tasks_federation import FederationTaskClient


# ---------------------------------------------------------------- P0-3 客户端
class _FakeWs:
    def __init__(self):
        self.inbox = queue.Queue()
        self.sent = []
        self._lock = threading.Lock()

    def recv(self):
        return self.inbox.get()

    def send(self, text):
        with self._lock:
            self.sent.append(json.loads(text))

    def close(self):
        self.inbox.put(None)

    def replies(self, reply_to):
        with self._lock:
            return [f for f in self.sent if f.get('replyTo') == reply_to]


def _wait_for(pred, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_slow_handler_does_not_block_recv_loop():
    release = threading.Event()
    started = threading.Event()

    def slow_exec(payload, actor):
        started.set()
        assert release.wait(10)
        return {'out': 'slow-done'}

    ws = _FakeWs()
    client = FederationClient(
        'http://hub:6789', 'm1', 'M1',
        scope={'capabilities': {'exec': 'write', 'files': 'read'}},
        handlers={'exec.run': slow_exec,
                  'file.list': lambda p, a: {'files': []}},
        connect=lambda url: ws,
        pinned_public=load_identity()['public'])
    ws.inbox.put(json.dumps({'type': 'challenge',
                             'payload': {'challenge': 'c1'}}))
    thread = threading.Thread(target=client._session, daemon=True)
    thread.start()
    try:
        ws.inbox.put(json.dumps(sign_frame(
            {'id': 'r-exec', 'type': 'exec.run', 'actor': 'lead:1',
             'payload': {'command': 'sleep 99'}})))
        assert started.wait(5), 'exec handler 未启动'
        # exec 还堵在 handler 里时, 后续帧必须照常处理回包
        ws.inbox.put(json.dumps(sign_frame(
            {'id': 'r-file', 'type': 'file.list', 'actor': 'lead:1',
             'payload': {}})))
        assert _wait_for(lambda: ws.replies('r-file')), \
            '耗时 handler 堵住了 recv 循环'
        assert ws.replies('r-file')[0]['payload'] == {'files': []}
        assert not ws.replies('r-exec')
        release.set()
        assert _wait_for(lambda: ws.replies('r-exec'))
        assert ws.replies('r-exec')[0]['payload'] == {'out': 'slow-done'}
    finally:
        release.set()
        client.stop()
        ws.inbox.put(None)
        thread.join(timeout=5)


def test_slow_handler_error_replies_500_async():
    def boom(payload, actor):
        raise RuntimeError('kaboom')

    client = FederationClient(
        'http://hub:6789', 'm1', 'M1',
        scope={'capabilities': {'tasks': 'write'}},
        handlers={'task.create': boom},
        pinned_public=load_identity()['public'])
    frame = sign_frame({'id': 'r1', 'type': 'task.create',
                        'actor': 'lead:1', 'payload': {}})
    # 同步入口语义不变 (既有调用方/测试), 异常回 500 不抛
    reply = client.handle_frame(frame)
    assert reply['payload']['code'] == 500
    client.stop()


# ---------------------------------------------------------------- P0-3 镜像退避
def _mirror_client(monkeypatch, responses):
    client = FederationTaskClient(cwd='/x', member='b')
    client.bid = 't1'
    calls = []

    def fake_call(method, path, payload=None, timeout=20):
        calls.append(path)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    client._call = fake_call
    sleeps = []

    def fake_sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= 5:
            client._closed = True

    monkeypatch.setattr('modules.tasks_federation.time.sleep', fake_sleep)
    return client, sleeps


def test_mirror_loop_backs_off_without_events(monkeypatch):
    client, sleeps = _mirror_client(
        monkeypatch, [(200, {'status': 'running', 'events': []})])
    client._mirrorLoop()
    assert sleeps == [0.2, 0.4, 0.8, 1.6, 2.0]   # 翻倍封顶 2s


def test_mirror_loop_resets_backoff_on_events(monkeypatch):
    event = {'seq': 1, 'type': 'assistant', 'text': 'hi'}
    client, sleeps = _mirror_client(monkeypatch, [
        (200, {'status': 'running', 'events': []}),
        (200, {'status': 'running', 'events': [event]}),
        (200, {'status': 'running', 'events': []}),
    ])
    client._mirrorLoop()
    assert sleeps[:2] == [0.2, 0.2]    # 有事件后退避重置, 不累积


# ---------------------------------------------------------------- P0-4 fed_update
def test_push_remote_non_json_uses_response_text(tmp_path, monkeypatch):
    bundle = tmp_path / 'bundle.zip'
    bundle.write_bytes(b'zip-bytes')

    class Resp:
        status_code = 500
        text = 'proxy exploded, not json'

        def json(self):
            raise ValueError('no json')

    monkeypatch.setattr(fed_update.requests, 'post',
                        lambda url, **kw: Resp())
    payload, code = fed_update._pushRemote(
        {'id': 'b', 'name': 'B', 'base': 'http://b:6789', 'token': 't'},
        str(bundle), 'b1', 'sha', {'title': 't'}, '')
    assert code == 500
    assert payload['member']['raw'] == 'proxy exploded, not json'


def _ws_remote():
    return {'id': 'nat1', 'name': 'NAT', 'base': '', 'token': '',
            'transport': 'ws', 'terminal': True, 'apps': [], 'files': False}


def test_hub_status_ws_member_online_and_offline(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    remote = _ws_remote()
    monkeypatch.setattr(fed_update.federation, 'remotes', lambda: [remote])
    monkeypatch.setattr(fed_update.federation, 'findRemote',
                        lambda mid: remote if mid == 'nat1' else None)
    # WS 成员绝不能走 HTTP _memberInfo/_memberNodes (base 为空必炸)
    monkeypatch.setattr(fed_update, '_memberInfo',
                        lambda r: (_ for _ in ()).throw(AssertionError('http')))
    monkeypatch.setattr(fed_update, '_memberNodes',
                        lambda r: (_ for _ in ()).throw(AssertionError('http')))
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(fed_update.blueprint)
    c = app.test_client()

    seed, _ = fc.generate_keypair()
    import os, tempfile
    from modules.federation.queue import OfflineQueue
    reg = HubRegistry(lambda mid: fc.public_from_seed(seed),
                      queue=OfflineQueue(os.path.join(
                          tempfile.mkdtemp(), 'q.json')))
    monkeypatch.setattr('modules.federation.ws_hub.registry', lambda: reg)
    payload = {'memberId': 'nat1', 'name': 'NAT',
               'challenge': reg.issue_challenge(), 'ts': int(time.time()),
               'scope': {'capabilities': {'update': True}},
               'report': {'build': 'b-ws-1', 'commit': 'c' * 40,
                          'codeRev': 'c' * 40, 'dirty': False,
                          'updateState': 'done', 'message': ''}}
    payload['signature'] = fc.b64u(fc.sign(seed, hello_signed_bytes(payload)))
    conn, why = reg.handle_hello(
        {'id': 'h1', 'type': 'hello', 'payload': payload}, lambda f: None)
    assert conn is not None, why

    row = c.get('/api/settings/federation/update-status'
                ).get_json()['members'][0]
    assert row['transport'] == 'ws' and row['online'] is True
    assert row['build'] == 'b-ws-1' and row['enabled'] is True
    assert row['error'] == '' and row['nodes'] == []
    detail = c.get('/api/settings/federation/update-status?id=nat1'
                   ).get_json()['members'][0]
    assert detail['status']['state'] == 'done'

    reg.connection_lost(conn)
    row = c.get('/api/settings/federation/update-status'
                ).get_json()['members'][0]
    assert row['online'] is False and '离线' in row['error']
    assert row['relation'] == 'unreachable'
    assert row['build'] == 'b-ws-1'     # 离线仍显示上次已知 build
    detail = c.get('/api/settings/federation/update-status?id=nat1'
                   ).get_json()['members'][0]
    assert detail['status']['state'] == 'running'   # 轮询不误判终态


def test_push_remote_ws_error_codes_and_concurrency(tmp_path, monkeypatch):
    bundle = tmp_path / 'bundle.zip'
    bundle.write_bytes(b'zip')
    remote = _ws_remote()
    results = iter([
        {'error': '成员响应超时'},                       # 无 code -> 502
        {'error': 'unsupported', 'code': 'unsupported'},  # 非数字 -> 502
        {'error': '成员离线'},
        {'accepted': True, 'code': 202},
    ])
    seen = []

    class Reg:
        def call(self, mid, ftype, payload, actor, capability=None,
                 need='read', timeout=30):
            seen.append(ftype)
            return next(results)

    monkeypatch.setattr('modules.federation.ws_hub.registry', lambda: Reg())
    codes = [fed_update._pushRemoteWs(remote, str(bundle), 'b1', 'sha', {})[1]
             for _ in range(4)]
    assert codes == [502, 502, 502, 202]
    assert fed_update._downloadTokens == {}
    # 并发推送同成员: 409 且不下发 offer
    assert fed_update._beginPush('nat1')
    try:
        payload, code = fed_update._pushRemoteWs(
            remote, str(bundle), 'b1', 'sha', {})
        assert code == 409 and '已在推送中' in payload['error']
        assert seen == ['update.offer'] * 4
    finally:
        fed_update._endPush('nat1')


# ---------------------------------------------------------------- P0-4 federation
def test_ws_upstream_https_slice_and_ws_transport(monkeypatch):
    remotes = {
        'h': {'id': 'h', 'name': 'H', 'base': 'https://h.example:6789',
              'token': 'tok', 'terminal': True, 'transport': 'pull'},
        'p': {'id': 'p', 'name': 'P', 'base': 'http://p.example:6789',
              'token': 'tok', 'terminal': True, 'transport': 'pull'},
        'w': dict(_ws_remote(), id='w'),
    }
    monkeypatch.setattr(federation, 'findRemote', lambda mid: remotes.get(mid))
    federation._owners.update({'s-h': 'h', 's-p': 'p', 's-w': 'w'})
    try:
        url, headers = federation.wsUpstreamFor('s-h', 'x=1')
        assert url == 'wss://h.example:6789/api/terminal/ws?x=1'
        url, _ = federation.wsUpstreamFor('s-p')
        assert url == 'ws://p.example:6789/api/terminal/ws'
        assert federation.wsUpstreamFor('s-w') is None
        assert federation.killUpstreamFor('s-w') is None
    finally:
        for sid in ('s-h', 's-p', 's-w'):
            federation._owners.pop(sid, None)


# ---------------------------------------------------------------- P0-4 hub pending
def _registry_with_member():
    seed, _ = fc.generate_keypair()
    import os, tempfile
    from modules.federation.queue import OfflineQueue
    reg = HubRegistry(lambda mid: fc.public_from_seed(seed)
                      if mid == 'm1' else None,
                      queue=OfflineQueue(os.path.join(
                          tempfile.mkdtemp(), 'q.json')))

    def hello(send):
        payload = {'memberId': 'm1', 'name': 'M1',
                   'challenge': reg.issue_challenge(),
                   'ts': int(time.time()),
                   'scope': {'capabilities': {'exec': 'write'}}}
        payload['signature'] = fc.b64u(
            fc.sign(seed, hello_signed_bytes(payload)))
        conn, why = reg.handle_hello(
            {'id': 'h', 'type': 'hello', 'payload': payload}, send)
        assert conn is not None, why
        return conn

    return reg, hello


def _call_in_thread(reg, ftype='exec.run', timeout=30):
    out = {}
    thread = threading.Thread(
        target=lambda: out.update(reg.call(
            'm1', ftype, {}, 'lead:1', 'exec', 'write', timeout=timeout)),
        daemon=True)
    thread.start()
    return thread, out


def test_hub_disconnect_wakes_pending():
    reg, hello = _registry_with_member()
    conn = hello(lambda f: None)
    thread, out = _call_in_thread(reg)
    assert _wait_for(lambda: bool(conn.pending))
    reg.connection_lost(conn)
    thread.join(timeout=5)
    assert not thread.is_alive(), '断连未唤醒 pending, 调用方等满超时'
    assert out['code'] == 502 and '断开' in out['error']
    # 断连后新 call 走离线路径, task.create 排队等重连
    assert reg.call('m1', 'exec.run', {}, 'lead:1')['error'] == '成员离线'
    assert reg.call('m1', 'task.create', {}, 'lead:1')['queued']


def test_hub_replace_wakes_pending_of_old_conn():
    reg, hello = _registry_with_member()
    old = hello(lambda f: None)
    thread, out = _call_in_thread(reg)
    assert _wait_for(lambda: bool(old.pending))
    new = hello(lambda f: None)         # 新连接顶替旧连接
    thread.join(timeout=5)
    assert not thread.is_alive(), '顶替未唤醒旧连接 pending'
    assert out['code'] == 502
    assert reg.connections['m1'] is new and not new.closed
    # 旧连接的 finally (connection_lost) 不能误伤新连接
    reg.connection_lost(old)
    assert not new.closed and new.last_seen > 0
