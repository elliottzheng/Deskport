# -*- coding: utf-8 -*-
"""联邦邀请接入（批次 JOIN）：邀请码生命周期、敲门验码/探测/落盘、成员侧敲门转述。"""
import json
import time

import pytest

import config
from modules.federation import join as federation_join


GOOD = {'code': 'deadbeef' * 4, 'id': 'win4710', 'name': 'i7-4710MQ',
        'token': 'tok-member-12345', 'port': 6789}


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = str(tmp_path / 'state')
    monkeypatch.setattr(config, 'stateDir', lambda: state)
    monkeypatch.setattr(federation_join, '_joinFails', {})
    store = [{'id': 'existing', 'name': '已有', 'base': 'http://10.0.0.9:6789',
              'token': 'tok-existing-1', 'terminal': True, 'apps': ['yuanchuang'],
              'files': True, 'filesWrite': False, 'models': [], 'model': 'm',
              'maxRunning': 2}]
    monkeypatch.setattr(config, 'getRemotes', lambda: [dict(r) for r in store])
    monkeypatch.setattr(config, 'setRemotes',
                        lambda rows: store.__setitem__(slice(None), [dict(r) for r in rows]))
    return {'state': state, 'store': store}


@pytest.fixture
def anonClient(env):
    from app import create_app
    app, _sock = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def ownerClient(env):
    from app import create_app
    app, _sock = create_app()
    app.config.update(TESTING=True)
    c = app.test_client()
    with c.session_transaction() as sess:
        sess['authenticated'] = True
    return c


def writeInvite(state, code=GOOD['code'], expiresInSec=1800):
    now = int(time.time())
    with open(state + '/federation-invite.json', 'w', encoding='utf-8') as f:
        json.dump({'code': code, 'issuedAt': now,
                   'expiresAt': now + expiresInSec,
                   'hint': 'http://10.126.126.2:8000'}, f, ensure_ascii=False)


def knock(client, **over):
    payload = dict(GOOD)
    payload.update(over)
    return client.post('/api/federation/join', json=payload,
                       environ_base={'REMOTE_ADDR': '10.126.126.5'})


def test_invite_lifecycle_and_one_time(ownerClient, anonClient, env, monkeypatch):
    monkeypatch.setattr(federation_join, '_probe', lambda base, token: None)
    r = ownerClient.post('/api/settings/federation/invite', json={})
    assert r.status_code == 200
    inv = r.get_json()['invite']
    assert inv['code'] and inv['expiresInSec'] > 0 and inv['hint'].startswith('http')
    # GET 能看到同一个有效码
    cur = ownerClient.get('/api/settings/federation/invite').get_json()['invite']
    assert cur['code'] == inv['code']
    # 敲门成功（免登录也放行：错误是端点业务错误而非守卫 unauthorized）
    r = knock(anonClient, code=inv['code'])
    assert r.status_code == 200 and r.get_json()['ok'] is True
    assert r.get_json()['base'] == 'http://10.126.126.5:6789'
    assert r.get_json()['updated'] is False
    # 新成员缺省策略：只接终端
    joined = [x for x in env['store'] if x['id'] == 'win4710'][0]
    assert joined['terminal'] is True and joined['files'] is False
    assert joined['apps'] == [] and joined['filesWrite'] is False
    # 一次性：同码第二次敲门被拒
    r2 = knock(anonClient, code=inv['code'])
    assert r2.status_code == 403 and '邀请码无效' in r2.get_json()['error']
    # 吊销
    r3 = ownerClient.post('/api/settings/federation/invite', json={'revoke': True})
    assert r3.status_code == 200
    assert ownerClient.get('/api/settings/federation/invite').get_json()['invite'] is None


def test_join_rejects_bad_or_expired_code(anonClient, env):
    writeInvite(env['state'])
    r = knock(anonClient, code='wrong-code')
    assert r.status_code == 403 and '邀请码无效' in r.get_json()['error']
    # 过期
    writeInvite(env['state'], expiresInSec=-1)
    r = knock(anonClient)
    assert r.status_code == 400 and '过期' in r.get_json()['error']
    # 都没写盘
    assert [x for x in env['store'] if x['id'] == 'win4710'] == []


def test_join_validates_payload(anonClient, env):
    writeInvite(env['state'])
    for field, bad in (('id', 'BAD ID'), ('name', ''), ('token', '短'),
                       ('port', 70000)):
        r = knock(anonClient, **{field: bad})
        assert r.status_code == 400, field
    assert [x for x in env['store'] if x['id'] == 'win4710'] == []


def test_join_probe_failure_honest_no_fallback(anonClient, env, monkeypatch):
    writeInvite(env['state'])
    monkeypatch.setattr(federation_join, '_probe',
                        lambda base, token: '探测 http://10.126.126.5:6789 不可达')
    r = knock(anonClient)
    assert r.status_code == 502 and '不可达' in r.get_json()['error']
    # 探测失败不销毁邀请码：改对网络重试能过
    monkeypatch.setattr(federation_join, '_probe', lambda base, token: None)
    assert knock(anonClient).status_code == 200


def test_join_updates_existing_keeps_strategy(anonClient, env, monkeypatch):
    writeInvite(env['state'])
    monkeypatch.setattr(federation_join, '_probe', lambda base, token: None)
    r = knock(anonClient, id='existing')
    assert r.status_code == 200 and r.get_json()['updated'] is True
    row = env['store'][0]
    assert row['base'] == 'http://10.126.126.5:6789'   # 地址刷新
    assert row['files'] is True and row['apps'] == ['yuanchuang']   # 策略保住
    assert row['maxRunning'] == 2 and row['model'] == 'm'


def test_probe_distinguishes_offline_and_bad_token(monkeypatch):
    class Resp:
        def __init__(self, status):
            self.status_code = status
            self.headers = {}

    class Sess:
        def __init__(self, result):
            self.result = result

        def get(self, url, headers=None, timeout=None):
            kind, val = self.result
            if kind == 'exc':
                raise val
            return Resp(val)

    import requests as requestsLib
    monkeypatch.setattr(federation_join, '_directSession',
                        lambda: Sess(('exc', requestsLib.ConnectionError('boom'))))
    assert '不可达' in federation_join._probe('http://x:1', 'tok')
    monkeypatch.setattr(federation_join, '_directSession',
                        lambda: Sess(('code', 401)))
    assert '401' in federation_join._probe('http://x:1', 'tok')
    monkeypatch.setattr(federation_join, '_directSession',
                        lambda: Sess(('code', 200)))
    assert federation_join._probe('http://x:1', 'tok') is None


def test_join_rate_limited(anonClient, env):
    for _ in range(federation_join.JOIN_MAX_FAILS):
        knock(anonClient, code='wrong')      # 每次都失败并记一笔
    r = knock(anonClient, code='wrong')
    assert r.status_code == 429


def test_join_out_relays_and_requires_token(ownerClient, env, monkeypatch):
    from flask import jsonify

    monkeypatch.setattr(config, 'getFederationToken', lambda: 'tok-member-12345')

    class Resp:
        def __init__(self, status, body):
            self.status_code = status
            self._body = body
            self.headers = {'Content-Type': 'application/json'}

        def json(self):
            return self._body

    class Sess:
        def __init__(self, status, body, seen):
            self.status, self.body, self.seen = status, body, seen

        def post(self, url, json=None, timeout=None):
            self.seen.update(url=url, payload=json)
            return Resp(self.status, self.body)

    seen = {}
    monkeypatch.setattr(federation_join, '_directSession',
                        lambda: Sess(200, {'ok': True, 'id': 'win4710',
                                           'base': 'http://10.126.126.5:6789',
                                           'note': '已加入'}, seen))
    r = ownerClient.post('/api/settings/federation/join', json={
        'hub': 'http://10.126.126.2:8000/', 'code': 'invite-code-1',
        'id': 'win4710', 'name': 'i7-4710MQ'})
    assert r.status_code == 200 and r.get_json()['ok'] is True
    assert seen['url'] == 'http://10.126.126.2:8000/api/federation/join'   # 尾斜杠剥掉
    assert 'token' not in seen['payload']  # WS 加入不发令牌 (P0-2)
    # hub 拒绝时原样转述状态码与错误
    monkeypatch.setattr(federation_join, '_directSession',
                        lambda: Sess(502, {'error': '探测不可达'}, {}))
    r = ownerClient.post('/api/settings/federation/join', json={
        'hub': 'http://10.126.126.2:8000', 'code': 'invite-code-1',
        'id': 'win4710', 'name': 'i7-4710MQ'})
    assert r.status_code == 502 and '不可达' in r.get_json()['error']


def test_join_out_requires_local_token_and_valid_input(ownerClient, env,
                                                       monkeypatch):
    monkeypatch.setattr(config, 'getFederationToken', lambda: '')
    # pull 传输仍要求本机联邦令牌; 缺省 ws 传输靠公钥, 不要求令牌
    r = ownerClient.post('/api/settings/federation/join', json={
        'hub': 'http://hub:8000', 'code': 'c', 'id': 'win4710', 'name': 'n',
        'transport': 'pull'})
    assert r.status_code == 400 and '本机联邦令牌' in r.get_json()['error']
    monkeypatch.setattr(config, 'getFederationToken', lambda: 'tok-member-12345')
    r = ownerClient.post('/api/settings/federation/join', json={
        'hub': 'ftp://nope', 'code': 'c', 'id': 'win4710', 'name': 'n'})
    assert r.status_code == 400 and 'http' in r.get_json()['error']


def test_join_ws_transport_registers_public_key_no_probe(anonClient, env):
    """WS 成员敲门: 不探测回连, 登记公钥+transport, 回 hubPublic 供钉扎。"""
    from modules.federation import crypto as fc
    writeInvite(env['state'])
    _seed, public = fc.generate_keypair()
    r = knock(anonClient, transport='ws', publicKey=fc.b64u(public),
              token='', port=0)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body['transport'] == 'ws' and body['hubPublic']
    joined = [x for x in env['store'] if x['id'] == 'win4710'][0]
    assert joined['transport'] == 'ws'
    assert joined['publicKey'] == fc.b64u(public)
    # 公钥格式不对拒绝, 且不销毁邀请码可重试
    writeInvite(env['state'])
    r = knock(anonClient, transport='ws', publicKey='bad', token='', port=0)
    assert r.status_code == 400 and '公钥' in r.get_json()['error']


def test_remove_member_kicks_ws_connection(env, monkeypatch):
    """删成员同时踢 WS 活连接: 注册表摘除、pending 唤醒、bye+close、
    之后帧不再处理; 不存在的 id 忽略, ids 类型不对 400。"""
    import threading

    from flask import Flask

    from modules import agent_api
    from modules.federation.ws import normalize_scope
    from modules.federation.ws_hub import MemberConnection, registry

    monkeypatch.setattr(agent_api, 'requireAgentScope',
                        lambda scope=None: ({'name': 't'}, None))
    monkeypatch.setattr(config, 'load',
                        lambda: {'remotes': [dict(r) for r in env['store']]})
    sent, closed = [], []
    conn = MemberConnection('existing', '已有', normalize_scope(None),
                            sent.append)
    conn.close = lambda: closed.append(True)
    event, box = threading.Event(), []
    conn.pending['req-1'] = (event, box)
    conn.queue = [(9999999999, {'type': 'task.create'})]
    reg = registry()
    reg.connections['existing'] = conn
    app = Flask(__name__)
    try:
        with app.test_request_context(
                '/api/agent/federation/remove-member', method='POST',
                json={'ids': ['existing', 'ghost']}):
            resp = federation_join._agentRemoveMember()
        body = resp.get_json()
        assert body['removed'] == ['existing']
        assert body['kicked'] == ['existing']
        assert body['remaining'] == []
        assert env['store'] == []
        assert 'existing' not in reg.connections
        assert conn.closed and conn.queue == [] and closed == [True]
        assert event.is_set() and box[0]['payload']['code'] == 403
        assert sent and sent[-1]['type'] == 'bye'
        # 被踢后帧不再处理 (ping 不回 pong)
        reg.handle_frame(conn, {'type': 'ping', 'id': 'p1'})
        assert len(sent) == 1
        with app.test_request_context(
                '/api/agent/federation/remove-member', method='POST',
                json={'ids': 'existing'}):
            resp, code = federation_join._agentRemoveMember()
        assert code == 400
    finally:
        reg.connections.pop('existing', None)
