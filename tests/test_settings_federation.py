# -*- coding: utf-8 -*-
"""联邦设置：本机令牌与远端机器列表的读写、校验与机器选项。"""
import json
import os
import shutil
import subprocess

import pytest

import config
from modules.federation import update as fed_update, core as federation


@pytest.fixture()
def cfgfile(tmp_path, monkeypatch):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'port': 6788, 'password': 'test'}), encoding='utf-8')
    monkeypatch.setattr(config, 'CONFIG_PATH', str(path))
    config._cache.update(mtime=None, data=None)
    yield path
    config._cache.update(mtime=None, data=None)


@pytest.fixture()
def client():
    from app import app
    app.config.update(TESTING=True)
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        yield c


def test_federation_disabled_by_default(cfgfile):
    assert config.getFederationToken() == ''
    assert config.getRemotes() == []
    assert federation.machineOptions() == [{'id': '', 'name': '本机'}]


def test_set_token_empty_disables(cfgfile):
    config.setFederationToken('abcdefgh')
    assert config.getFederationToken() == 'abcdefgh'
    config.setFederationToken('')
    assert config.getFederationToken() == ''
    assert json.loads(cfgfile.read_text(encoding='utf-8'))['federationToken'] == ''


def test_set_remotes_roundtrip(cfgfile):
    remotes = [{'id': 'win4710', 'name': 'i7-4710MQ',
                'base': 'http://10.126.126.3:6789/', 'token': 'vn1WdB7IAKfd'}]
    config.setRemotes(remotes)
    assert config.getRemotes() == [{'id': 'win4710', 'name': 'i7-4710MQ',
                                    'base': 'http://10.126.126.3:6789',
                                    'token': 'vn1WdB7IAKfd',
                                    'terminal': True, 'apps': [], 'files': False,
                                    'filesWrite': False,
                                    'models': [], 'model': '',
                                    'maxRunning': None, 'transport': 'pull', 'publicKey': ''}]   # 策略缺省: 接终端, 不接应用/文件, 模型未声明, 并发上限未声明(继承 taskMaxRunning)
    # 其他配置键保留
    assert json.loads(cfgfile.read_text(encoding='utf-8'))['port'] == 6788
    assert federation.machineOptions() == [
        {'id': '', 'name': '本机'},
        {'id': 'win4710', 'name': 'i7-4710MQ'},
    ]


def test_token_api_roundtrip(client, cfgfile):
    resp = client.get('/api/settings/federation')
    assert resp.status_code == 200
    assert resp.get_json()['token'] == ''
    assert resp.get_json()['remotes'] == []
    assert resp.get_json()['machines'] == [{'id': '', 'name': '本机'}]

    resp = client.post('/api/settings/federation/token', json={'token': 'tok-12345678'})
    assert resp.status_code == 200
    assert resp.get_json()['token'] == 'tok-12345678'
    assert config.getFederationToken() == 'tok-12345678'


def test_token_api_rejects_bad_shape(client, cfgfile):
    for bad in ['short', 'has space!', 'x' * 65, '中文令牌']:
        resp = client.post('/api/settings/federation/token', json={'token': bad})
        assert resp.status_code == 400, bad
    assert config.getFederationToken() == ''
    # 空串合法：表示关闭联邦接入
    resp = client.post('/api/settings/federation/token', json={'token': ''})
    assert resp.status_code == 200


def test_remotes_api_roundtrip(client, cfgfile):
    payload = {'remotes': [
        {'id': 'r-1', 'name': '办公室台式机', 'base': 'http://10.0.0.2:6789', 'token': 'aaaaaaaa',
         'terminal': False, 'apps': ['yuanchuang']},
        {'id': 'r-2', 'name': '家里服务器', 'base': 'https://home.example.com', 'token': ''},
    ]}
    resp = client.post('/api/settings/federation/remotes', json=payload)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    machines = resp.get_json()['machines']
    assert machines[0] == {'id': '', 'name': '本机'}
    assert [m['id'] for m in machines[1:]] == ['r-2']              # terminal=false 不出现在新建会话选项
    assert config.getRemotes()[0]['base'] == 'http://10.0.0.2:6789'
    assert config.getRemotes()[0]['terminal'] is False             # 策略键原样保留
    assert config.getRemotes()[0]['apps'] == ['yuanchuang']
    assert config.getRemotes()[1]['terminal'] is True and config.getRemotes()[1]['apps'] == []
    # 远端令牌不回传到 machines 列表
    assert all('token' not in m for m in machines[1:])


@pytest.mark.parametrize('bad', [
    {'id': 'r1', 'name': 'x' * 25, 'base': 'http://a:1', 'token': ''},
    {'id': 'r1', 'name': 'ok', 'base': 'ftp://a:1', 'token': ''},
    {'id': 'r1', 'name': 'ok', 'base': '', 'token': ''},
    {'id': 'r1', 'name': 'ok', 'base': 'http://a:1', 'token': 't' * 129},
    {'id': 'BAD', 'name': 'ok', 'base': 'http://a:1', 'token': ''},   # 允许: 自动转小写
    {'id': 'r 1', 'name': 'ok', 'base': 'http://a:1', 'token': ''},
    {'id': '', 'name': 'ok', 'base': 'http://a:1', 'token': ''},
])
def test_remotes_api_rejects_bad_entry(client, cfgfile, bad):
    resp = client.post('/api/settings/federation/remotes', json={'remotes': [bad]})
    if bad['id'] == 'BAD':
        assert resp.status_code == 200
        assert config.getRemotes()[0]['id'] == 'bad'
        return
    assert resp.status_code == 400, bad
    assert config.getRemotes() == []


def test_remotes_api_files_write_roundtrip(client, cfgfile):
    payload = {'remotes': [
        {'id': 'r-1', 'name': '办公室台式机', 'base': 'http://10.0.0.2:6789',
         'token': 'aaaaaaaa', 'files': True, 'filesWrite': True},
    ]}
    resp = client.post('/api/settings/federation/remotes', json=payload)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert config.getRemotes()[0]['filesWrite'] is True
    assert json.loads(cfgfile.read_text(encoding='utf-8'))['remotes'][0]['filesWrite'] is True


def test_remotes_api_files_write_requires_files(client, cfgfile):
    """files=false + filesWrite=true 落盘前归一为 false：页面不会出现矛盾态。"""
    resp = client.post('/api/settings/federation/remotes', json={'remotes': [
        {'id': 'r1', 'name': 'a', 'base': 'http://a:1', 'token': '',
         'files': False, 'filesWrite': True},
    ]})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()['remotes'][0]['filesWrite'] is False
    assert config.getRemotes()[0]['filesWrite'] is False
    stored = json.loads(cfgfile.read_text(encoding='utf-8'))['remotes'][0]
    assert stored['files'] is False and stored['filesWrite'] is False
    # 设置页 GET 拿到的也是 false —— 勾选框不会再「勾着但灰掉」
    got = client.get('/api/settings/federation').get_json()['remotes'][0]
    assert got['filesWrite'] is False


def test_hand_edited_contradiction_is_normalized(cfgfile):
    """手改 config.json 写出 files=false, filesWrite=true 时，读侧同样归一。"""
    cfgfile.write_text(json.dumps({'remotes': [
        {'id': 'r1', 'name': 'a', 'base': 'http://a:1', 'token': '',
         'files': False, 'filesWrite': True},
    ]}), encoding='utf-8')
    config._cache.update(mtime=None, data=None)
    assert config.getRemotes()[0]['filesWrite'] is False


def test_remotes_api_rejects_non_bool_files_write(client, cfgfile):
    resp = client.post('/api/settings/federation/remotes', json={'remotes': [
        {'id': 'r1', 'name': 'a', 'base': 'http://a:1', 'token': '',
         'filesWrite': 'yes'},
    ]})
    assert resp.status_code == 400
    assert config.getRemotes() == []


def test_remotes_api_rejects_duplicate_id(client, cfgfile):
    resp = client.post('/api/settings/federation/remotes', json={'remotes': [
        {'id': 'r1', 'name': 'a', 'base': 'http://a:1', 'token': ''},
        {'id': 'r1', 'name': 'b', 'base': 'http://b:2', 'token': ''},
    ]})
    assert resp.status_code == 400
    assert config.getRemotes() == []


def test_remotes_api_rejects_non_list(client, cfgfile):
    resp = client.post('/api/settings/federation/remotes', json={'remotes': 'nope'})
    assert resp.status_code == 400


def test_federation_api_requires_login(tmp_path, monkeypatch):
    from app import app
    app.config.update(TESTING=True)
    with app.test_client() as c:
        assert c.get('/api/settings/federation').status_code == 401


@pytest.mark.parametrize('member,expected', [
    ({'build': 'member-build', 'commit': 'a' * 40}, ('codeRev', True, False, False)),
    ({'build': 'hub-build', 'commit': 'b' * 40}, ('codeRev', False, True, True)),
    ({'build': 'hub-build'}, ('build', None, True, False)),
    ({'build': 'old-build'}, ('build', None, False, True)),
])
def test_update_delta_prefers_code_rev(member, expected):
    hub = {'build': 'hub-build', 'commit': 'a' * 40}
    update = {'build': 'hub-build', 'title': '同一摘要', 'urgency': 'normal'}
    info = dict(member, applied={'title': '同一摘要', 'urgency': 'normal'})
    delta = fed_update._memberDelta(info, update, hub)
    assert (delta['compareBy'], delta['codeRevMatch'], delta['buildMatch'],
            delta['needsUpdate']) == expected
    assert delta['hubCodeRev'] == 'a' * 40
    assert delta['memberCodeRev'] == member.get('commit', '')


def test_federation_dashboard_shows_code_version():
    root = os.path.dirname(os.path.dirname(__file__))
    with open(os.path.join(root, 'frontend', 'settings.html'), encoding='utf-8') as f:
        html = f.read()
    assert 'fedHubCodeRev' in html and 'remoteCodeRev(r)' in html
    assert '代码：' in html and 'shortCodeRev' in html


def test_federation_dashboard_compares_code_version():
    node = shutil.which('node')
    if not node:
        pytest.skip('node not found')
    root = os.path.dirname(os.path.dirname(__file__))
    script = os.path.join(root, 'frontend', 'assets', 'js', 'settings-federation.js')
    probe = r'''
const fs = require('fs');
const vm = require('vm');
const sandbox = {window: {}};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);
const methods = sandbox.window.WPSettingsFederation.mixin().methods;
const commit = 'a'.repeat(40);
const ctx = {
    fedHubBuild: '20261219-100000', fedHubCommit: commit, fedHubCodeRev: commit,
    fedUpdateInfo: {title: 'new'}, fedBuilds: {},
};
Object.assign(ctx, methods);
function check(member) {
    ctx.fedBuilds = {b: member};
    const row = {id: 'b'};
    return {hint: methods.remoteUpdateHint.call(ctx, row),
            delta: methods.remoteDelta.call(ctx, row),
            rev: methods.remoteCodeRev.call(ctx, row)};
}
console.log(JSON.stringify({
    same: check({build: '20261219-200000', commit: commit, enabled: true}),
    different: check({build: '20261218-100000', commit: 'b'.repeat(40), enabled: true}),
    old: check({build: '20261218-100000', enabled: true}),
    down: check({error: '成员不可达'}),
    short: methods.shortCodeRev.call(ctx, commit + '-dirty'),
}));
'''
    res = subprocess.run([node, '-e', probe, script],
                         capture_output=True, text=True, encoding='utf-8', timeout=20)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data['same']['hint'] == '同代码（构建戳不同）'
    assert data['same']['delta'] is False
    assert data['different']['delta'] is True
    assert '构建号不同' in data['old']['hint'] and data['old']['delta'] is True
    assert data['down']['hint'] == '成员不可达' and data['down']['delta'] is False
    assert data['short'] == 'a' * 12 + '…'


def test_update_all_requires_login(monkeypatch):
    from app import app
    from modules.federation import update as fed_update
    monkeypatch.setattr(fed_update.federation, 'remotes', lambda: [])
    app.config.update(TESTING=True)
    with app.test_client() as c:
        assert c.post('/api/settings/federation/update-all', json={}).status_code == 401


def test_update_all_accepts_full_federation_token(cfgfile, monkeypatch):
    from app import app
    from modules.federation import update as fed_update
    config.setFederationToken('fed-token-123')
    monkeypatch.setattr(fed_update.federation, 'remotes', lambda: [])
    monkeypatch.setattr(fed_update, '_bundleBytes', lambda: ('', 'b-test', ''))
    app.config.update(TESTING=True)
    with app.test_client() as c:
        r = c.post('/api/settings/federation/update-all', json={},
                   headers={'X-Deskport-Token': 'fed-token-123'})
    assert r.status_code == 202 and r.get_json()['async'] is True
    assert r.get_json()['members'] == []


def test_settings_federation_update_ui_contract():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(repo, 'frontend', 'settings.html'), encoding='utf-8') as f:
        html = f.read()
    with open(os.path.join(repo, 'frontend', 'assets', 'js', 'settings-federation.js'), encoding='utf-8') as f:
        js = f.read()
    for marker in ('id="fed-update-stale"', 'id="fed-update-all"',
                   'id="fed-update-results"', 'id="fed-update-skipped"',
                   'fedUpdateStale', 'remoteNodes(r)', '@click="pushUpdateAll"'):
        assert marker in html
    assert '/api/settings/federation/update-all' in js
    assert 'summaryWarning(this.fedUpdateStale, this.fedUpdateReason)' in js
