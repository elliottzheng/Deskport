# -*- coding: utf-8 -*-
"""成员端联邦写根白名单的设置接口：读写、逐项校验、清空即拒绝。"""
import json
import os

import pytest

import config
from modules import federation_write as fw


@pytest.fixture(autouse=True)
def cleanRoots():
    config.setFederationRoots([])
    fw.setAllowAllWrite(False)
    yield
    config.setFederationRoots([])
    fw.setAllowAllWrite(False)


@pytest.fixture()
def client():
    from app import app
    app.config.update(TESTING=True)
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        yield c


def _fed():
    return {'X-Deskport-From': 'hub', 'X-Deskport-Actor': '10.0.0.5'}


def _newFolder(client, root, name):
    return client.post('/api/files/new-folder',
                       json={'path': str(root), 'name': name}, headers=_fed())


def test_roots_default_empty(client):
    data = client.get('/api/settings/federation').get_json()
    assert data['roots'] == []
    assert data['maxRoots'] == fw.MAX_ROOTS
    assert fw.checkPaths(['E:\\whatever.txt'])[0] is False


def test_add_root_takes_effect_without_restart(client, tmp_path):
    root = tmp_path / 'share'
    root.mkdir()
    resp = client.post('/api/settings/federation/roots',
                       json={'roots': [str(root)]})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    normalized = fw.normalizePath(str(root))
    assert resp.get_json()['roots'] == [normalized]
    assert client.get('/api/settings/federation').get_json()['roots'] == [normalized]
    stored = json.loads(open(config.CONFIG_PATH, encoding='utf-8').read())
    assert stored['federationRoots'] == [normalized]

    # 同一进程、未重启：白名单立即生效
    assert fw.checkPaths([str(root / 'a.txt')])[0] is True
    assert _newFolder(client, root, 'made').status_code == 200
    assert (root / 'made').is_dir()


def test_clear_roots_denies_immediately(client, tmp_path):
    root = tmp_path / 'share'
    root.mkdir()
    client.post('/api/settings/federation/roots', json={'roots': [str(root)]})
    assert _newFolder(client, root, 'before').status_code == 200

    resp = client.post('/api/settings/federation/roots', json={'roots': []})
    assert resp.status_code == 200
    assert resp.get_json()['roots'] == []

    denied = _newFolder(client, root, 'after')
    assert denied.status_code == 403
    assert not (root / 'after').exists()
    ok, why = fw.checkPaths([str(root / 'a.txt')])
    assert not ok and 'federationRoots' in why


@pytest.mark.parametrize('bad', [
    'relative\\x.txt',
    '..',
    '..\\..\\Windows',
    'C:relative',
    '\\\\.\\PhysicalDrive0',
    '',
    '   ',
])
def test_rejects_bad_item_and_keeps_previous(client, tmp_path, bad):
    root = tmp_path / 'share'
    root.mkdir()
    client.post('/api/settings/federation/roots', json={'roots': [str(root)]})
    before = config.load()['federationRoots']

    resp = client.post('/api/settings/federation/roots',
                       json={'roots': [str(root), bad]})
    assert resp.status_code == 400, bad
    assert '第 2 项' in resp.get_json()['error']
    assert config.load()['federationRoots'] == before
    # 未写入：原有目录仍生效
    assert _newFolder(client, root, 'still-ok').status_code == 200


@pytest.mark.parametrize('payload', [None, 'nope', 42, [1], [None], ['']])
def test_rejects_bad_shape(client, payload):
    resp = client.post('/api/settings/federation/roots', json={'roots': payload})
    assert resp.status_code == 400
    assert config.load()['federationRoots'] == []


def test_rejects_too_many_roots(client, tmp_path):
    roots = [str(tmp_path / ('d%d' % i)) for i in range(fw.MAX_ROOTS + 1)]
    resp = client.post('/api/settings/federation/roots', json={'roots': roots})
    assert resp.status_code == 400
    assert config.load()['federationRoots'] == []


def test_dedupe_and_normalize(client, tmp_path):
    root = tmp_path / 'share'
    root.mkdir()
    same = str(root)
    data = client.post('/api/settings/federation/roots',
                       json={'roots': [same, same + os.sep]}).get_json()
    assert data['roots'] == [fw.normalizePath(same)]


def test_rejects_existing_file_as_root(client, tmp_path):
    """文件不能当可写根：只校验形状会让写端点把文件当目录用。"""
    path = tmp_path / 'a.txt'
    path.write_text('x', encoding='utf-8')
    resp = client.post('/api/settings/federation/roots',
                       json={'roots': [str(path)]})
    assert resp.status_code == 400
    assert '目录' in resp.get_json()['error']
    assert config.load()['federationRoots'] == []


def test_allows_missing_root(client, tmp_path):
    """不存在的目录仍放行：目录可能还没建，UNC 共享也可能临时离线。"""
    missing = tmp_path / 'not-created-yet'
    resp = client.post('/api/settings/federation/roots',
                       json={'roots': [str(missing)]})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()['roots'] == [fw.normalizePath(str(missing))]


def test_unc_root_accepted_without_probing_share(client, monkeypatch):
    """UNC 根不做存在性探测：离线共享一次 stat/isdir 也会等网络超时。"""
    probed = []
    realExists, realIsdir = os.path.exists, os.path.isdir

    def spyExists(path):
        probed.append(str(path))
        return realExists(path)

    def spyIsdir(path):
        probed.append(str(path))
        return realIsdir(path)

    monkeypatch.setattr(fw.os.path, 'exists', spyExists)
    monkeypatch.setattr(fw.os.path, 'isdir', spyIsdir)
    resp = client.post('/api/settings/federation/roots',
                       json={'roots': [r'\\nas\team']})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()['roots'] == [r'\\nas\team']
    assert not [p for p in probed if p.startswith('\\\\')]
    assert fw.isExistingFile(r'\\nas\team') is False


def test_roots_api_requires_login():
    from app import app
    app.config.update(TESTING=True)
    with app.test_client() as c:
        resp = c.post('/api/settings/federation/roots', json={'roots': []})
        assert resp.status_code == 401
    assert config.load()['federationRoots'] == []

def test_allow_all_opens_write_without_roots(client, tmp_path):
    """一键「完全文件访问」：不看目录白名单，但只查路径合法性。"""
    assert client.get('/api/settings/federation').get_json()['allowAllWrite'] is False
    assert fw.checkPaths([r'E:\whatever.txt'])[0] is False     # 空根仍一律拒

    resp = client.post('/api/settings/federation/roots', json={'allowAll': True})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()['allowAllWrite'] is True
    data = client.get('/api/settings/federation').get_json()
    assert data['allowAllWrite'] is True and data['roots'] == []
    assert fw.checkPaths([r'E:\whatever.txt'])[0] is True

    info = client.get('/api/files/federation-info').get_json()
    assert info['writeRootsConfigured'] is True and info['allowAllWrite'] is True

    # 相对路径仍然非法（完全访问不等于什么都能写）
    assert fw.checkPaths(['relative.txt'])[0] is False

    client.post('/api/settings/federation/roots', json={'allowAll': False})
    assert fw.checkPaths([r'E:\whatever.txt'])[0] is False


def test_allow_all_keeps_existing_roots(client, tmp_path):
    root = tmp_path / 'share'
    root.mkdir()
    client.post('/api/settings/federation/roots', json={'roots': [str(root)]})
    client.post('/api/settings/federation/roots', json={'allowAll': True})
    data = client.get('/api/settings/federation').get_json()
    assert data['allowAllWrite'] is True
    assert data['roots'] == [fw.normalizePath(str(root))]      # 列表没被冲掉


def test_allow_all_lets_member_write_any_dir(client, tmp_path):
    """完全文件访问下，联邦写端点对任意目录都放行（白名单为空也一样）。"""
    target = tmp_path / 'anywhere'
    target.mkdir()
    assert _newFolder(client, target, 'nope').status_code == 403
    client.post('/api/settings/federation/roots', json={'allowAll': True})
    resp = _newFolder(client, target, 'made-here')
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert (target / 'made-here').is_dir()


# ---------------------------------------------------------------- 一键完全访问

def _fakeMember(monkeypatch, status=200, payload=None):
    from modules import settings as settingsModule
    calls = {}

    class Resp(object):
        status_code = status
        headers = {'Content-Type': 'application/json'}

        def json(self):
            return dict(payload or {'ok': True, 'allowAllWrite': True})

    def post(url, **kw):
        calls['url'] = url
        calls['json'] = kw.get('json')
        calls['headers'] = kw.get('headers')
        if status >= 500:
            import requests
            raise requests.RequestException('boom')
        return Resp()

    monkeypatch.setattr(settingsModule.requests, 'post', post)
    return calls


def test_grant_full_access_opens_both_sides(client, monkeypatch):
    calls = _fakeMember(monkeypatch)
    stored = {}
    monkeypatch.setattr(config, 'getRemotes', lambda: [
        {'id': 'b', 'name': 'B机', 'base': 'http://b:6789', 'token': 'tok-b',
         'files': False, 'filesWrite': False}])
    monkeypatch.setattr(config, 'setRemotes',
                        lambda rs: stored.update({'remotes': [dict(r) for r in rs]}))
    resp = client.post('/api/settings/federation/grant-full-access', json={'id': 'b'})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body['local'] == {'files': True, 'filesWrite': True}
    assert body['member']['allowAllWrite'] is True
    # 成员侧真的被调了 allowAll=true
    assert calls['url'] == 'http://b:6789/api/settings/federation/roots'
    assert calls['json'] == {'allowAll': True}
    assert calls['headers']['X-Deskport-Token'] == 'tok-b'
    assert stored['remotes'][0]['files'] is True
    assert stored['remotes'][0]['filesWrite'] is True


def test_grant_full_access_can_revoke(client, monkeypatch):
    calls = _fakeMember(monkeypatch, payload={'ok': True, 'allowAllWrite': False})
    stored = {}
    monkeypatch.setattr(config, 'getRemotes', lambda: [
        {'id': 'b', 'name': 'B机', 'base': 'http://b:6789', 'token': 'tok-b',
         'files': True, 'filesWrite': True}])
    monkeypatch.setattr(config, 'setRemotes',
                        lambda rs: stored.update({'remotes': [dict(r) for r in rs]}))
    resp = client.post('/api/settings/federation/grant-full-access',
                       json={'id': 'b', 'allow': False})
    assert resp.status_code == 200
    assert calls['json'] == {'allowAll': False}
    assert stored['remotes'][0]['files'] is False
    assert resp.get_json()['local'] == {'files': False, 'filesWrite': False}


def test_grant_full_access_member_down_reports_but_keeps_local(client, monkeypatch):
    _fakeMember(monkeypatch, status=503)
    stored = {}
    monkeypatch.setattr(config, 'getRemotes', lambda: [
        {'id': 'b', 'name': 'B机', 'base': 'http://b:6789', 'token': 'tok-b',
         'files': False, 'filesWrite': False}])
    monkeypatch.setattr(config, 'setRemotes',
                        lambda rs: stored.update({'remotes': [dict(r) for r in rs]}))
    resp = client.post('/api/settings/federation/grant-full-access', json={'id': 'b'})
    assert resp.status_code == 502
    assert '不可达' in resp.get_json()['error']
    assert stored['remotes'][0]['files'] is True        # 本机侧已经放开
