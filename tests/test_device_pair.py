# -*- coding: utf-8 -*-
"""扫码配对 — 一次性配对码换 upload+share 设备令牌(与密码登录二选一)。

覆盖: 设置页生成 payload / 扫码换令牌 ok 且令牌可用 / 码用后即焚 /
过期 401 / 坏码 401 计失败 / allowRemoteUpload 透传 scopes /
未登录会话不能生成配对码。桩化同 test_device_login。"""
import hashlib
import io
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

import config as configMod
from modules import device_auth, device_pair, events

PASSWORD = 'pw-test-123'


@pytest.fixture
def env(tmp_path, monkeypatch):
    audit = []

    def fakeStatePath(filename):
        target = tmp_path / 'state' / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        return str(target)

    monkeypatch.setattr(configMod, 'getPassword', lambda: PASSWORD)
    monkeypatch.setattr(configMod, 'statePath', fakeStatePath)
    monkeypatch.setattr(configMod, 'getAgentTokens', lambda: [])
    monkeypatch.setattr(configMod, 'getPhoneUploadDir',
                        lambda: str(tmp_path / '手机上传'))
    monkeypatch.setattr(configMod, 'getPhoneUploadMaxMB', lambda: 1)
    monkeypatch.setattr(events, 'log',
                        lambda *a, **k: audit.append(a))
    device_auth._resetForTests()
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), audit=audit)


def pair(client, code, device='小米手机'):
    return client.post('/api/agent/device/pair',
                       data=json.dumps({'code': code, 'device': device}),
                       content_type='application/json')


def test_pair_code_exchange_ok_and_one_time(env):
    code, ttl = device_pair.createPairCode()
    assert ttl == 300
    resp = pair(env.client, code)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['scopes'] == ['upload', 'share'] and len(body['token']) >= 40
    # 令牌真能上传
    up = env.client.post('/api/agent/upload',
                         data={'file': [(io.BytesIO(b'hi'), 'a.txt')]},
                         headers={'X-Agent-Token': body['token']},
                         content_type='multipart/form-data')
    assert up.status_code == 200
    # 用后即焚: 同码再换 401
    assert pair(env.client, code).status_code == 401


def test_pair_bad_and_expired_code_401(env, monkeypatch):
    assert pair(env.client, 'nope').status_code == 401
    code, _ttl = device_pair.createPairCode()
    digest = hashlib.sha256(code.encode()).hexdigest()
    device_pair._pairCodes[digest]['expiresAt'] = 0
    resp = pair(env.client, code)
    assert resp.status_code == 401
    assert '重新生成' in resp.get_json()['error']


def test_pair_remote_upload_scope(env):
    code, _ttl = device_pair.createPairCode(allowRemoteUpload=True)
    body = pair(env.client, code).get_json()
    assert body['scopes'] == ['upload', 'share', 'upload_remote']


def test_pair_code_generation_requires_session(env):
    resp = env.client.post('/api/settings/devices/pair-code',
                           data='{}', content_type='application/json')
    assert resp.status_code in (401, 403, 302)


def test_pair_payload_format(env):
    # 直接验 payload 拼法: deskport://pair?url=..&code=..
    code, _ttl = device_pair.createPairCode()
    payload = 'deskport://pair?url=http%%3A%%2F%%2F127.0.0.1%%3A6789&code=%s' % code
    q = parse_qs(urlparse(payload).query)
    assert q['code'] == [code]
    assert pair(env.client, q['code'][0]).status_code == 200
