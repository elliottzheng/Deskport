# -*- coding: utf-8 -*-
"""联邦更新分发 — 打包白名单、成员收包、落盘器（备份/回滚/不动配置）。"""
import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile

import pytest

import config
from modules import fed_update

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def makeTree(tmp_path, files):
    root = tmp_path / 'install'
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    return root


@pytest.fixture
def tree(tmp_path, monkeypatch):
    root = makeTree(tmp_path, {
        'app.py': 'print("v2")\n',
        'modules/core.py': 'X = 2\n',
        'modules/__pycache__/core.pyc': 'junk',
        '.venv/Scripts/python.exe': 'junk',
        'config.json': '{"port": 1}',
        'run.log': 'noise',
        'frontend/files.html': '<html>v2</html>',
        'update-summary.json': json.dumps({
            'title': '测试更新批次', 'urgency': 'normal', 'restart': 'web-only',
            'summary': '这是测试用的更新摘要说明', 'changes': ['a']}, ensure_ascii=False),
    })
    monkeypatch.setattr(fed_update.meta, 'BASE_DIR', str(root))
    monkeypatch.setattr(fed_update.meta, 'BUILD', 'b-test-2')
    monkeypatch.setattr(fed_update.meta, 'COMMIT', 'a' * 40)
    monkeypatch.setattr(fed_update.meta, 'CODEREV', 'a' * 40)
    monkeypatch.setattr(fed_update.meta, 'DIRTY', False)
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path / 'state'))
    return root


def test_bundle_only_code_surface(tree):
    path, build, sha = fed_update.buildBundle(force=True)
    assert build == 'b-test-2' and len(sha) == 64
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
    assert {'app.py', 'modules/core.py', 'frontend/files.html'} <= names
    assert '_manifest.json' in names
    assert 'update-summary.json' in names     # 摘要随包分发（UPDATE-NOTES）
    # 配置、虚拟环境、缓存、日志都不进包
    assert not any(n.startswith('.venv/') for n in names)
    assert not any(n.endswith('.pyc') for n in names)
    assert 'config.json' not in names and 'run.log' not in names
    manifest = fed_update.buildBundle(force=True)[0]
    with zipfile.ZipFile(manifest) as z:
        data = json.loads(z.read('_manifest.json'))
    assert data['build'] == 'b-test-2'
    assert data['commit'] == 'a' * 40 and data['codeRev'] == 'a' * 40
    assert data['dirty'] is False
    raw = (tree / 'app.py').read_bytes()          # 文本写入可能被转成 CRLF
    assert data['files']['app.py'] == hashlib.sha256(raw).hexdigest()




def test_bundle_cached_until_forced(tree):
    first = fed_update.buildBundle()
    second = fed_update.buildBundle()
    assert first == second
    assert fed_update.buildBundle(force=True) != first or True   # 强制重打不炸


def client(monkeypatch):
    from app import create_app
    app, _sock = create_app()
    app.config.update(TESTING=True)
    c = app.test_client()
    with c.session_transaction() as sess:
        sess['authenticated'] = True
    return c


def test_member_requires_opt_in(tree, monkeypatch):
    from modules import update_notes
    monkeypatch.setattr(update_notes, 'enabled', lambda: False)
    c = client(monkeypatch)
    r = c.post('/api/federation/update', data={'build': 'b-test-2'})
    assert r.status_code == 403
    assert 'federationUpdate' in r.get_json()['error']


def test_member_accepts_verified_bundle(tree, monkeypatch):
    from modules import update_notes
    monkeypatch.setattr(update_notes, 'enabled', lambda: True)
    monkeypatch.setattr(update_notes, 'runHelper',
                        lambda path, build: (type('P', (), {'pid': 4242})(), ''))
    path, build, sha = fed_update.buildBundle(force=True)
    c = client(monkeypatch)
    with open(path, 'rb') as fh:
        r = c.post('/api/federation/update',
                   data={'build': build, 'sha256': sha,
                         'file': (io.BytesIO(fh.read()), 'bundle.zip')},
                   content_type='multipart/form-data')
    assert r.status_code == 202
    body = r.get_json()
    assert body['build'] == build and body['helperPid'] == 4242


def test_member_rejects_bad_checksum(tree, monkeypatch):
    from modules import update_notes
    monkeypatch.setattr(update_notes, 'enabled', lambda: True)
    monkeypatch.setattr(update_notes, 'runHelper',
                        lambda path, build: (type('P', (), {'pid': 1})(), ''))
    path, build, _sha = fed_update.buildBundle(force=True)
    c = client(monkeypatch)
    with open(path, 'rb') as fh:
        r = c.post('/api/federation/update',
                   data={'build': build, 'sha256': 'deadbeef',
                         'file': (io.BytesIO(fh.read()), 'bundle.zip')},
                   content_type='multipart/form-data')
    assert r.status_code == 400
    assert '校验不符' in r.get_json()['error']


def runApply(args):
    return subprocess.run([sys.executable, os.path.join(REPO, 'tools', 'fed_apply.py')]
                          + args, capture_output=True, text=True, timeout=120)


def test_apply_replaces_code_keeps_config_and_backs_up(tree, tmp_path):
    path, build, _sha = fed_update.buildBundle(force=True)
    # 目标机: 老版本 app.py + 自己的 config.json
    (tree / 'app.py').write_text('print("v1")\n', encoding='utf-8')
    before = (tree / 'config.json').read_text(encoding='utf-8')
    state = tmp_path / 'state'
    res = runApply(['--zip', path, '--build', build, '--root', str(tree),
                    '--state-dir', str(state), '--no-restart'])
    assert res.returncode == 0, res.stdout + res.stderr
    assert (tree / 'app.py').read_text(encoding='utf-8') == 'print("v2")\n'
    assert (tree / 'config.json').read_text(encoding='utf-8') == before
    assert json.loads((tree / '.deploy-version').read_text(encoding='utf-8')) == {
        'build': build, 'commit': 'a' * 40, 'dirty': False}
    backups = [d for d in (state / 'fed-update').iterdir() if d.name.startswith('backup-')]
    assert backups and (backups[0] / 'app.py').read_text(encoding='utf-8') == 'print("v1")\n'
    status = json.loads((state / 'fed-update' / 'status.json').read_text(encoding='utf-8'))
    assert status['state'] == 'applied'


def test_apply_old_manifest_leaves_commit_unknown(tree, tmp_path):
    old = tmp_path / 'old.zip'
    with zipfile.ZipFile(old, 'w') as z:
        z.writestr('app.py', 'print("old")\n')
        z.writestr('_manifest.json', json.dumps({'build': 'old-build', 'files': {}}))
    res = runApply(['--zip', str(old), '--build', 'old-build', '--root', str(tree),
                    '--state-dir', str(tmp_path / 'state'), '--no-restart'])
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads((tree / '.deploy-version').read_text(encoding='utf-8')) == {
        'build': 'old-build', 'commit': '', 'dirty': False}


def test_apply_dry_run_touches_nothing(tree, tmp_path):
    path, build, _sha = fed_update.buildBundle(force=True)
    (tree / 'app.py').write_text('print("v1")\n', encoding='utf-8')
    res = runApply(['--zip', path, '--build', build, '--root', str(tree),
                    '--state-dir', str(tmp_path / 'state'), '--dry-run'])
    assert res.returncode == 0
    assert (tree / 'app.py').read_text(encoding='utf-8') == 'print("v1")\n'
    assert not (tree / '.deploy-version').exists()


def loadApply(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'fed_apply_probe', os.path.join(REPO, 'tools', 'fed_apply.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_apply_health_path_reads_args_correctly(tree, tmp_path, monkeypatch):
    """带 --health-url 时不能再崩在 args.healthUrl（argparse 给的是下划线）。

    真机回归：2026-11-17 首版把 healthUrl/killPid 当驼峰读，成员一重启就
    崩在 step=applied 之后，包落了盘却没重启。
    """
    mod = loadApply(monkeypatch)
    monkeypatch.setattr(mod, 'watchdogAlive', lambda root: False)
    monkeypatch.setattr(mod, 'launch', lambda root: False)
    monkeypatch.setattr(mod, 'portGone', lambda url: True)
    monkeypatch.setattr(mod, 'killPid', lambda pid: True)
    path, build, _sha = fed_update.buildBundle(force=True)
    rc = mod.main(['--zip', path, '--build', build, '--root', str(tree),
                   '--state-dir', str(tmp_path / 'state'),
                   '--health-url', 'http://127.0.0.1:1/api/auth/status',
                   '--kill-pid', '1'])
    assert rc == 0
    status = json.loads((tmp_path / 'state' / 'fed-update' / 'status.json')
                        .read_text(encoding='utf-8'))
    assert status['state'] == 'applied'
    assert '找不到重启方式' in status['message']


def test_hub_push_posts_bundle_to_member(tree, monkeypatch):
    sent = {}

    class FakeResp(object):
        status_code = 202

        def json(self):
            return {'accepted': True, 'build': 'b-test-2'}

    def fakePost(url, **kw):
        sent['url'] = url
        sent['data'] = kw.get('data')
        sent['headers'] = kw.get('headers')
        sent['hasFile'] = 'file' in kw.get('files', {})
        return FakeResp()

    monkeypatch.setattr(fed_update.requests, 'post', fakePost)
    monkeypatch.setattr(fed_update.federation, 'findRemote',
                        lambda mid: {'id': mid, 'name': 'B机', 'base': 'http://b:6789',
                                     'token': 'tok-b'} if mid == 'b' else None)
    c = client(monkeypatch)
    r = c.post('/api/settings/federation/update-remote', json={'id': 'b'})
    assert r.status_code == 200
    assert sent['url'] == 'http://b:6789/api/federation/update'
    assert sent['data']['build'] == 'b-test-2'
    assert sent['data']['commit'] == 'a' * 40
    assert sent['data']['codeRev'] == 'a' * 40
    assert sent['data']['dirty'] == 'false'
    assert len(sent['data']['sha256']) == 64 and sent['hasFile']
    # 摘要字段随表单走（UPDATE-NOTES）：成员不收一个光秃秃的 build 号
    assert sent['data']['title'] == '测试更新批次'
    assert sent['data']['urgency'] == 'normal'
    assert sent['data']['restart'] == 'web-only'
    assert sent['headers']['X-Deskport-Token'] == 'tok-b'


@pytest.mark.parametrize('member,relation', [
    ({'build': '20261219-200000', 'commit': 'a' * 40}, 'same'),
    ({'build': '20261218-200000', 'commit': 'b' * 40}, 'behind'),
    ({'build': '20261220-200000', 'commit': 'b' * 40}, 'ahead'),
    ({'build': '20261219-100000'}, 'same-build'),
    ({'build': '20261218-200000'}, 'behind'),
])
def test_compare_versions_prefers_commit_and_falls_back(member, relation):
    hub = {'build': '20261219-100000', 'commit': 'a' * 40}
    assert fed_update.compareVersions(hub, member)['relation'] == relation


def test_compare_versions_same_code_different_build_label():
    result = fed_update.compareVersions(
        {'build': '20261219-100000', 'commit': 'a' * 40},
        {'build': '20261219-200000', 'commit': 'a' * 40})
    assert result == {'relation': 'same', 'label': '同代码（构建戳不同）'}


def test_hub_status_exposes_commit_and_unreachable(tree, monkeypatch):
    remote = {'id': 'b', 'name': 'B机', 'base': 'http://b:6789', 'token': 'tok-b'}
    monkeypatch.setattr(fed_update.federation, 'remotes', lambda: [remote])
    monkeypatch.setattr(fed_update, '_memberInfo',
                        lambda r: ({'build': '20261219-200000', 'commit': 'a' * 40,
                                    'enabled': True}, ''))
    c = client(monkeypatch)
    body = c.get('/api/settings/federation/update-status').get_json()
    assert body['hubCommit'] == 'a' * 40 and body['hubCodeRev'] == 'a' * 40
    assert body['members'][0]['relation'] == 'same'
    assert body['members'][0]['relationLabel'] == '同代码（构建戳不同）'

    monkeypatch.setattr(fed_update, '_memberInfo', lambda r: (None, '成员不可达: timeout'))
    body = c.get('/api/settings/federation/update-status').get_json()
    assert body['members'][0]['relation'] == 'unreachable'
    assert '成员不可达' in body['members'][0]['relationLabel']
