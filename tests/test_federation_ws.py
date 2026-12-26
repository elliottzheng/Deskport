# -*- coding: utf-8 -*-
"""联邦 WS 反向通道 + 授权 + 直连票据 (2026-12-26 设计落地)。"""
import time

import pytest

from modules import federation_crypto as fc
from modules.federation_client import FederationClient
from modules.federation_ws import (HubRegistry, RevocationStore,
                                   hello_signed_bytes,
                                   check_command, normalize_scope,
                                   verify_direct_ticket)


def test_ed25519_roundtrip_and_tamper():
    seed, public = fc.generate_keypair()
    sig = fc.sign(seed, b'hello')
    assert fc.verify(public, b'hello', sig)
    assert not fc.verify(public, b'hellx', sig)
    assert not fc.verify(public, b'hello', sig[:-1] + bytes([sig[-1] ^ 1]))


def test_ticket_one_day_and_expiry():
    seed, public = fc.generate_keypair()
    ticket, claims = fc.issue_ticket(seed, {'actor': 'lead:1'})
    assert claims['exp'] - claims['iat'] == 24 * 3600
    assert fc.verify_ticket(public, ticket)['actor'] == 'lead:1'
    assert fc.verify_ticket(public, ticket, now=claims['exp'] + 1000) is None


def test_scope_defaults_conservative_actor_full():
    scope = normalize_scope(None)
    assert scope['capabilities']['tasks'] == 'write'
    assert scope['capabilities']['exec'] == 'none'
    ok, _ = check_command(scope, 'lead:abc', 'tasks', 'write')
    assert ok
    ok, why = check_command(scope, 'lead:abc', 'exec', 'read')
    assert not ok and 'exec' in why


def test_actor_deny_and_downgrade():
    scope = normalize_scope({'capabilities': {'exec': 'write'},
                             'actors': {'lead:bad': 'deny',
                                        'lead:ro': 'read'}})
    assert not check_command(scope, 'lead:bad', 'exec', 'read')[0]
    assert check_command(scope, 'lead:ro', 'exec', 'read')[0]
    assert not check_command(scope, 'lead:ro', 'exec', 'write')[0]
    assert check_command(scope, 'lead:other', 'exec', 'write')[0]


def _registry(member_seed):
    import os, tempfile
    from modules.federation_queue import OfflineQueue
    public = fc.public_from_seed(member_seed)
    queue = OfflineQueue(os.path.join(tempfile.mkdtemp(), 'q.json'))
    return HubRegistry(lambda mid: public if mid == 'm1' else None,
                       queue=queue)


def _hello(member_seed, member_id='m1', scope=None, challenge=''):
    payload = {'memberId': member_id, 'name': 'M1', 'challenge': challenge,
               'ts': int(time.time()), 'scope': scope, 'protocol': 1}
    payload['signature'] = fc.b64u(fc.sign(member_seed,
                                           hello_signed_bytes(payload)))
    return {'id': 'h1', 'type': 'hello', 'payload': payload}


def test_hub_hello_verify_and_replace():
    seed, _ = fc.generate_keypair()
    reg = _registry(seed)
    sent = []
    conn, why = reg.handle_hello(_hello(seed, challenge=reg.issue_challenge()), sent.append)
    assert conn is not None and sent[-1]['type'] == 'welcome'
    conn2, _ = reg.handle_hello(_hello(seed, challenge=reg.issue_challenge()), sent.append)
    assert reg.connections['m1'] is conn2
    bad = _hello(seed, challenge=reg.issue_challenge())
    bad['payload']['signature'] = fc.b64u(b'\x00' * 64)
    conn3, why = reg.handle_hello(bad, sent.append)
    assert conn3 is None and '验签' in why


def test_hub_call_dispatch_and_offline_queue():
    seed, _ = fc.generate_keypair()
    reg = _registry(seed)
    sent = []
    conn, _ = reg.handle_hello(_hello(seed, challenge=reg.issue_challenge()), sent.append)
    # 成员侧回帧模拟: send 时立即 reply
    orig_send = conn.send

    def replying(frame):
        orig_send(frame)
        if frame.get('type') == 'task.create':
            reg.handle_frame(conn, {'type': 'task.create.result',
                                    'replyTo': frame['id'],
                                    'payload': {'taskId': 't1'}})
    conn.send = replying
    out = reg.call('m1', 'task.create', {}, 'lead:1', 'tasks', 'write')
    assert out == {'taskId': 't1'}
    # 未登记成员不入队 (Gemini P1-2 幽灵队列), 只读查询直接报离线
    out = reg.call('ghost', 'task.create', {}, 'lead:1')
    assert out['code'] == 403 and '未登记' in out['error']
    assert 'ghost' not in reg.connections
    assert '离线' in reg.call('ghost', 'exec.run', {}, 'lead:1')['error']
    # 已登记成员离线: 任务创建排队落盘
    reg.connection_lost(conn)
    assert reg.call('m1', 'task.create', {}, 'lead:1')['queued']


def test_member_client_rechecks_scope():
    from modules.federation_ws import sign_frame, load_identity
    client = FederationClient('http://hub:6789', 'm1', 'M1',
                              handlers={'exec.run': lambda p, a: {'out': 'ok'}},
                              pinned_public=load_identity()['public'])
    frame = sign_frame({'id': 'r1', 'type': 'exec.run', 'actor': 'lead:1',
                        'payload': {}})
    reply = client.handle_frame(frame)
    assert reply['payload']['code'] == 403      # 缺省 exec none, 本地复核拒绝
    client.scope = normalize_scope({'capabilities': {'exec': 'write'}})
    frame2 = sign_frame({'id': 'r1b', 'type': 'exec.run', 'actor': 'lead:1',
                         'payload': {}})
    assert client.handle_frame(frame2)['payload'] == {'out': 'ok'}
    unknown = client.handle_frame(sign_frame(
        {'id': 'r2', 'type': 'nope.x', 'actor': 'lead:1', 'payload': {}}))
    assert unknown['payload']['code'] == 'unsupported'


def test_member_client_task_call_method_tier():
    """task.call 按 method 分档 (Gemini P0-1): GET=read, POST=write,
    能力声明与 actor 档两维都按此复核。"""
    from modules.federation_ws import sign_frame, load_identity
    pinned = load_identity()['public']
    handler = {'task.call': lambda p, a: {'status': 200}}

    def call(client, method, actor):
        return client.handle_frame(sign_frame({
            'type': 'task.call', 'actor': actor,
            'payload': {'method': method, 'path': '/api/tasks/t1'}}))

    # 能力只共享 read: 全权 actor 也只能 GET
    ro_cap = FederationClient(
        'http://hub:6789', 'm1', 'M1', handlers=handler,
        scope=normalize_scope({'capabilities': {'tasks': 'read'}}),
        pinned_public=pinned)
    assert call(ro_cap, 'GET', 'hub-owner')['payload'] == {'status': 200}
    assert call(ro_cap, 'POST', 'hub-owner')['payload']['code'] == 403
    # 能力 write 但 actor 只读档: GET 放行, POST 拒; write actor 全放行
    client = FederationClient(
        'http://hub:6789', 'm1', 'M1', handlers=handler,
        scope=normalize_scope({'capabilities': {'tasks': 'write'},
                               'actors': {'lead:ro': 'read',
                                          'lead:rw': 'write'}}),
        pinned_public=pinned)
    assert call(client, 'GET', 'lead:ro')['payload'] == {'status': 200}
    assert call(client, 'POST', 'lead:ro')['payload']['code'] == 403
    assert call(client, 'POST', 'lead:rw')['payload'] == {'status': 200}


def test_direct_ticket_revocation_and_cap():
    hub_seed, hub_public = fc.generate_keypair()
    ticket, claims = fc.issue_ticket(
        hub_seed, {'actor': 'lead:1', 'tier': 'full-scope',
                   'iss': 'hub-x', 'member': 'm1'})
    scope = normalize_scope(None)
    rev = RevocationStore()
    got, why = verify_direct_ticket(ticket, hub_public, scope, rev,
                                    member_id='m1')
    assert got['actor'] == 'lead:1'
    rev.revoke(jti=claims['jti'])
    got, why = verify_direct_ticket(ticket, hub_public, scope, rev,
                                    member_id='m1')
    assert got is None and '吊销' in why
    # 吊销名单版本增量应用 (离线成员重连补齐)
    member_rev = RevocationStore()
    assert member_rev.apply(rev.snapshot())
    assert not member_rev.apply(rev.snapshot())


def test_hello_replay_and_scope_tamper_rejected():
    seed, _ = fc.generate_keypair()
    reg = _registry(seed)
    frame = _hello(seed, challenge=reg.issue_challenge())
    conn, _ = reg.handle_hello(frame, [].append)
    assert conn is not None
    # 同一帧重放: challenge 已消费
    conn2, why = reg.handle_hello(frame, [].append)
    assert conn2 is None and 'challenge' in why
    # 改 scope 复用签名: 全字段签名覆盖, 验签失败
    frame2 = _hello(seed, challenge=reg.issue_challenge())
    frame2['payload']['scope'] = {'capabilities': {'exec': 'write'}}
    conn3, why = reg.handle_hello(frame2, [].append)
    assert conn3 is None and '验签' in why


def test_p1_ticket_member_binding_and_tier_cap():
    from modules import federation_crypto as fc
    from modules.federation_ws import (RevocationStore, issue_direct_ticket,
                                       verify_direct_ticket, hub_public,
                                       normalize_scope)
    scope = normalize_scope({'capabilities': {'tasks': 'write'},
                             'actors': {'lead:*': 'read'}})
    ticket, _ = issue_direct_ticket('lead:abc', tier='full-scope', member='m1')
    # 绑定 m1 的票据在 m2 上拒绝
    claims, why = verify_direct_ticket(ticket, hub_public(), scope,
                                       RevocationStore(), member_id='m2')
    assert claims is None and '绑定' in why
    # 在 m1 上通过, 有效档被成员 read 封顶 (票据 full-scope 不生效越权)
    claims, why = verify_direct_ticket(ticket, hub_public(), scope,
                                       RevocationStore(), member_id='m1')
    assert claims and claims['effectiveTier'] == 'read'


def test_p1_malformed_ticket_claims_no_exception():
    from modules import federation_crypto as fc
    seed, public = fc.generate_keypair()
    for bad in ('x', 'a.b.c', '', None, 123):
        assert fc.verify_ticket(public, bad) is None
    # 签名合法但 claims 畸形 (exp 非数字 / 非 dict) 不抛异常
    import json as _json
    for payload in ({'exp': 'soon'}, ['not', 'dict'], {'exp': None}):
        raw = _json.dumps(payload).encode()
        ticket = fc.b64u(raw) + '.' + fc.b64u(fc.sign(seed, raw))
        assert fc.verify_ticket(public, ticket) is None


def test_p1_identity_point_public_key_rejected():
    from modules import federation_crypto as fc
    # 单位元公钥 (0,1) 编码: y=1 -> 01 00...; 伪造签名须被拒
    identity_public = bytes([1]) + bytes(31)
    assert fc.verify(identity_public, b'msg', bytes(64)) is False


def test_p0_identity_public_forgery_rejected():
    """审计 P0 实证: R=r*B, S=r 对单位元公钥的伪造签名必须被拒。"""
    from modules import federation_crypto as fc
    identity_public = bytes([1]) + bytes(31)
    r = 12345
    R = fc._encodepoint(fc._scalarmult(fc._B, r))
    forged = R + fc._encodeint(r)
    assert fc.verify(identity_public, b'hello', forged) is False
    assert fc.is_valid_public(identity_public) is False
    _seed, public = fc.generate_keypair()
    assert fc.is_valid_public(public) is True
