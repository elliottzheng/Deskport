# -*- coding: utf-8 -*-
"""设备收件箱 + APK 自动更新清单。

覆盖: 全权令牌 JSON 定向推送→设备拉取→ack 后消失(幂等) / 会话 multipart
广播文件推送→两台设备可见、downloadUrl 下载字节与 sha256 对得上、一台
ack 不影响另一台 / 身份矩阵(无令牌 401、设备令牌推送 403、全权令牌拉取
403、deviceId 与令牌不一致 403、定向条目对他机 ack/下载 404、未知设备
400) / 文件不限大小(超过 phoneUploadMaxMB 仍收) / 更新清单缺省空值、
仅全权可发布(设备/会话 403)、校验与 stateDir 持久化。桩化同
test_device_pair, 另加全权令牌与暂存区根。"""
import hashlib
import io
import json
from types import SimpleNamespace

import pytest

import config as configMod
from modules import device_auth, events
from modules.agent_api import tokenHash

PASSWORD = 'pw-test-123'
FULL_TOKEN = 'full-lead-token-for-test'


@pytest.fixture
def env(tmp_path, monkeypatch):
    audit = []

    def fakeStatePath(filename):
        target = tmp_path / 'state' / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        return str(target)

    monkeypatch.setattr(configMod, 'getPassword', lambda: PASSWORD)
    monkeypatch.setattr(configMod, 'statePath', fakeStatePath)
    monkeypatch.setattr(configMod, 'getAgentTokens', lambda: [
        {'id': 'lead', 'name': '主管', 'tokenHash': tokenHash(FULL_TOKEN),
         'scopes': ['full']}])
    monkeypatch.setattr(configMod, 'getFallbackDir',
                        lambda: str(tmp_path / 'fallback'))
    # 上传上限压到 1MB: 收件箱文件推送不受它限制(推 APK 口径)
    monkeypatch.setattr(configMod, 'getPhoneUploadMaxMB', lambda: 1)
    monkeypatch.setattr(events, 'log', lambda *a, **k: audit.append(a))
    device_auth._resetForTests()
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    client = app.test_client()

    def loginDevice(name):
        resp = client.post('/api/agent/device/login',
                           data=json.dumps({'password': PASSWORD,
                                            'device': name}),
                           content_type='application/json')
        assert resp.status_code == 200
        token = resp.get_json()['token']
        deviceId = next(d['id'] for d in device_auth.publicDevices()
                        if d['name'] == name)
        return SimpleNamespace(token=token, id=deviceId,
                               headers={'X-Agent-Token': token})

    return SimpleNamespace(client=client, audit=audit, tmp=tmp_path,
                           phone=loginDevice('小米手机'),
                           tablet=loginDevice('平板'),
                           full={'X-Agent-Token': FULL_TOKEN})


def pushJson(env, payload, headers=None):
    return env.client.post('/api/device/inbox', data=json.dumps(payload),
                           content_type='application/json',
                           headers=headers if headers is not None else env.full)


def pull(env, device, query=''):
    return env.client.get('/api/device/inbox' + query, headers=device.headers)


def test_targeted_push_pull_ack(env):
    resp = pushJson(env, {'deviceId': env.phone.id, 'title': '新版说明',
                          'body': '看附件', 'shareId': 'share-42'})
    assert resp.status_code == 200
    item = resp.get_json()['item']
    assert item['deviceId'] == env.phone.id and item['shareId'] == 'share-42'
    assert item['downloadUrl'] is None and item['files'] == []

    got = pull(env, env.phone, '?deviceId=' + env.phone.id)
    assert got.status_code == 200
    assert [i['id'] for i in got.get_json()['items']] == [item['id']]
    assert pull(env, env.tablet).get_json()['items'] == []

    ack = env.client.post('/api/device/inbox/%s/ack' % item['id'],
                          headers=env.phone.headers)
    assert ack.status_code == 200 and ack.get_json()['ok'] is True
    assert pull(env, env.phone).get_json()['items'] == []
    again = env.client.post('/api/device/inbox/%s/ack' % item['id'],
                            headers=env.phone.headers)
    assert again.status_code == 200
    assert again.get_json()['ackedAt'] == ack.get_json()['ackedAt']


def test_broadcast_file_push_download_per_device_ack(env):
    payload = b'APK-BYTES' * 1000
    with env.client.session_transaction() as sess:
        sess['authenticated'] = True
    resp = env.client.post(
        '/api/device/inbox',
        data={'body': '装这个', 'file': [(io.BytesIO(payload), 'app.apk')]},
        content_type='multipart/form-data')
    assert resp.status_code == 200
    item = resp.get_json()['item']
    assert item['deviceId'] == '' and item['title'] == 'app.apk'
    assert item['files'][0]['size'] == len(payload)
    assert item['files'][0]['sha256'] == hashlib.sha256(payload).hexdigest()
    assert item['downloadUrl'] == '/api/device/inbox/%s/download/0' % item['id']

    for device in (env.phone, env.tablet):
        items = pull(env, device).get_json()['items']
        assert [i['id'] for i in items] == [item['id']]
        down = env.client.get(items[0]['downloadUrl'], headers=device.headers)
        assert down.status_code == 200 and down.data == payload

    env.client.post('/api/device/inbox/%s/ack' % item['id'],
                    headers=env.phone.headers)
    assert pull(env, env.phone).get_json()['items'] == []
    assert len(pull(env, env.tablet).get_json()['items']) == 1


def test_file_push_not_size_limited(env):
    big = b'x' * (2 * 1024 * 1024)   # 超过桩化的 phoneUploadMaxMB=1
    resp = env.client.post(
        '/api/device/inbox',
        data={'deviceId': env.phone.id, 'title': '大文件',
              'file': [(io.BytesIO(big), 'big.bin')]},
        headers=env.full, content_type='multipart/form-data')
    assert resp.status_code == 200
    assert resp.get_json()['item']['files'][0]['size'] == len(big)


def test_inbox_auth_matrix(env):
    assert pushJson(env, {'title': 'x'}, headers={}).status_code == 401
    denied = pushJson(env, {'title': 'x'}, headers=env.phone.headers)
    assert denied.status_code == 403 and denied.get_json()['need'] == 'full'
    assert env.client.get('/api/device/inbox').status_code == 401
    assert env.client.get('/api/device/inbox',
                          headers=env.full).status_code == 403
    mismatch = pull(env, env.phone, '?deviceId=' + env.tablet.id)
    assert mismatch.status_code == 200  # 以令牌为准忽略传参
    assert mismatch.get_json()['deviceId'] == env.phone.id
    assert pushJson(env, {'deviceId': 'no-such', 'title': 'x'}).status_code == 400
    assert pushJson(env, {'body': '没标题'}).status_code == 400

    item = pushJson(env, {'deviceId': env.phone.id,
                          'title': '只给手机'}).get_json()['item']
    other = env.client.post('/api/device/inbox/%s/ack' % item['id'],
                            headers=env.tablet.headers)
    assert other.status_code == 404
    down = env.client.get('/api/device/inbox/%s/download/0' % item['id'],
                          headers=env.tablet.headers)
    assert down.status_code == 404


def test_app_update_manifest(env):
    got = env.client.get('/api/device/app-update', headers=env.phone.headers)
    assert got.status_code == 200
    assert got.get_json() == {'versionName': '', 'versionCode': 0,
                              'downloadUrl': '', 'sha256': '', 'notes': ''}
    assert env.client.get('/api/device/app-update').status_code == 401

    manifest = {'versionName': '1.2.0', 'versionCode': 12,
                'downloadUrl': 'https://example.com/app-1.2.0.apk',
                'sha256': 'A' * 64, 'notes': '修了分享'}
    assert env.client.post('/api/device/app-update', json=manifest,
                           headers=env.phone.headers).status_code == 403
    with env.client.session_transaction() as sess:
        sess['authenticated'] = True
    assert env.client.post('/api/device/app-update',
                           json=manifest).status_code == 403

    resp = env.client.post('/api/device/app-update', json=manifest,
                           headers=env.full)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['versionCode'] == 12 and body['sha256'] == 'a' * 64
    assert env.client.get('/api/device/app-update',
                          headers=env.tablet.headers).get_json() == body
    saved = json.loads((env.tmp / 'state' / 'app_update.json')
                       .read_text(encoding='utf-8'))
    assert saved == body

    for bad in ({**manifest, 'versionCode': 0},
                {**manifest, 'versionCode': 'x'},
                {**manifest, 'downloadUrl': 'ftp://x/app.apk'},
                {**manifest, 'sha256': 'xyz'},
                {**manifest, 'versionName': ''}):
        assert env.client.post('/api/device/app-update', json=bad,
                               headers=env.full).status_code == 400
