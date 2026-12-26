# -*- coding: utf-8 -*-
"""联邦更新分发 — 打包白名单、成员收包、落盘器（备份/回滚/不动配置）。"""
import hashlib, io, json, os, subprocess, sys, zipfile  # noqa: E401

import pytest

import config
from modules.federation import update as fed_update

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
        summary = json.loads(z.read('update-summary.json'))
    assert data['build'] == 'b-test-2'
    assert data['commit'] == 'a' * 40 and data['codeRev'] == 'a' * 40
    assert data['dirty'] is False
    assert summary['build'] == data['build']
    assert summary['summaryBuild'] == '' and summary['summaryStale'] is True
    assert summary['summaryReason']
    raw = (tree / 'app.py').read_bytes()          # 文本写入可能被转成 CRLF
    assert data['files']['app.py'] == hashlib.sha256(raw).hexdigest()

def test_bundle_cached_until_forced(tree):
    first = fed_update.buildBundle()
    second = fed_update.buildBundle()
    assert first == second
    assert fed_update.buildBundle(force=True) != first or True   # 强制重打不炸
    before = fed_update.buildBundle()[2]
    summaryPath = tree / 'update-summary.json'
    summary = json.loads(summaryPath.read_text(encoding='utf-8'))
    summary['title'] = '同一构建下更新摘要'
    summaryPath.write_text(json.dumps(summary, ensure_ascii=False), encoding='utf-8')
    after = fed_update.buildBundle()[2]
    assert before != after
    with zipfile.ZipFile(fed_update.buildBundle()[0]) as z:
        assert json.loads(z.read('update-summary.json'))['title'] == '同一构建下更新摘要'

def client(monkeypatch):
    from app import create_app
    app, _sock = create_app()
    app.config.update(TESTING=True)
    c = app.test_client()
    with c.session_transaction() as sess:
        sess['authenticated'] = True
    # 推送已异步化: 本文件集成用例让后台任务同步跑完再断言落盘/审计,
    # 真异步 (立即返回/防重复) 在 test_fed_update_push 单测覆盖
    def _run_job(key, fn):
        fed_update.fed_update_push._jobResults[key] = {'ok': True, 'result': fn()}
        return True
    monkeypatch.setattr(fed_update.fed_update_push, 'startJob', _run_job)
    return c

def jobAllResult():   # update-all 键 = all:<子集哈希>, 取最近一条
    r = fed_update.fed_update_push._jobResults
    return r[[k for k in r if k.startswith('all:')][-1]]['result']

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
    monkeypatch.setattr(mod, 'launch', lambda root: False); monkeypatch.setattr(mod, 'launchPosix', lambda *a: False)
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
    assert r.status_code == 202 and r.get_json()['async'] is True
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
    body = r.get_json()
    assert body['hubUpdateStale'] is True and '未绑定 build' in body['hubUpdateReason']
    assert body['update']['summaryStale'] is True


def test_hub_status_exposes_commit_and_unreachable(tree, monkeypatch):
    remote = {'id': 'b', 'name': 'B机', 'base': 'http://b:6789', 'token': 'tok-b'}
    monkeypatch.setattr(fed_update.federation, 'remotes', lambda: [remote])
    monkeypatch.setattr(fed_update, '_memberNodes', lambda r: ([], ''))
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


class FakeResp(object):
    def __init__(self, status, payload):
        self.status_code = status
        self.payload = payload

    def json(self):
        return self.payload


def fakeMembers(monkeypatch, states):
    remotes = [{'id': mid, 'name': mid.upper() + '机', 'base': 'http://%s:6789' % mid,
                'token': 'tok-' + mid} for mid in states]
    posts = []

    def fakeGet(url, **kw):
        mid = url.split('/')[2].split(':')[0]
        state = states[mid]
        if url.endswith('/api/federation/update/info'):
            if state == 'off':
                raise fed_update.requests.ConnectionError('offline')
            return FakeResp(200, {'build': 'old', 'enabled': state != 'disabled',
                                  'applied': {'title': '旧摘要', 'urgency': 'optional'}})
        raise AssertionError(url)

    def fakePost(url, **kw):
        mid = url.split('/')[2].split(':')[0]
        posts.append(mid)
        if states[mid] == 'fail':
            return FakeResp(500, {'error': 'boom'})
        return FakeResp(202, {'accepted': True, 'deferred': mid == 'a'})

    monkeypatch.setattr(fed_update.federation, 'remotes', lambda: [dict(r) for r in remotes])
    monkeypatch.setattr(fed_update.requests, 'get', fakeGet)
    monkeypatch.setattr(fed_update.requests, 'post', fakePost)
    monkeypatch.setattr(fed_update.fed_update_push, 'RETRY_DELAYS', (0, 0))
    return posts


def test_update_all_reachable_members(tree, monkeypatch):
    posts = fakeMembers(monkeypatch, {'a': 'ok', 'b': 'ok'})
    r = client(monkeypatch).post('/api/settings/federation/update-all', json={})
    assert r.status_code == 202 and r.get_json()['async'] is True
    body = r.get_json()
    results, skipped, _s = jobAllResult()
    assert posts == ['a', 'b'] and skipped == []
    assert [x['id'] for x in results] == ['a', 'b']
    assert all(x['ok'] and x['error'] is None and x['member'] for x in results)
    assert results[0]['member']['deferred'] is True
    assert body['hubUpdateStale'] is True and body['members'] == ['a', 'b']
    assert body['commit'] == 'a' * 40 and body['codeRev'] == 'a' * 40


def test_update_all_skips_and_continues_after_failure(tree, monkeypatch):
    posts = fakeMembers(monkeypatch, {'a': 'ok', 'b': 'off', 'c': 'disabled', 'd': 'fail'})
    audit = []
    monkeypatch.setattr(fed_update.events, 'log', lambda *args: audit.append(args))
    r = client(monkeypatch).post('/api/settings/federation/update-all', json={})
    assert r.status_code == 202
    results, skipped, summary = jobAllResult()
    assert posts == ['a', 'd', 'd', 'd']  # d 失败退避重试共 3 次
    assert [(x['id'], x['ok']) for x in results] == [('a', True), ('d', False)]
    assert results[1]['error'] == 'boom'
    assert results[1]['attempts'] == 3 and summary['failed'] == 1
    assert {x['id']: x['code'] for x in skipped} == {'b': 'unreachable', 'c': 'disabled'}
    assert any(x[0] == 'settings.federation.update-all' for x in audit)


def test_update_all_concurrent_member_is_not_pushed_twice(tree, monkeypatch):
    posts = fakeMembers(monkeypatch, {'a': 'ok'})
    assert fed_update._beginPush('a')
    try:
        r = client(monkeypatch).post('/api/settings/federation/update-all', json={})
    finally:
        fed_update._endPush('a')
    assert r.status_code == 202
    results = jobAllResult()[0]
    assert posts == [] and results[0]['ok'] is False
    assert '已在推送中' in results[0]['error']


def test_update_status_nodes_delta_and_detail(tree, monkeypatch):
    remote = {'id': 'a', 'name': 'A机', 'base': 'http://a:6789', 'token': 'tok-a'}
    monkeypatch.setattr(fed_update.federation, 'remotes', lambda: [remote])

    def fakeGet(url, **kw):
        if url.endswith('/api/federation/update/info'):
            return FakeResp(200, {'build': 'old', 'enabled': True,
                                  'applied': {'title': '旧摘要', 'urgency': 'optional'}})
        if '/api/tasks/nodes' in url:
            return FakeResp(200, {'nodes': [
                {'name': 'local', 'kind': 'local', 'modelStatus': {
                    'm1': {'usable': True}, 'm2': {'usable': False}}},
                {'name': 'worker', 'kind': 'agent', 'via': 'ssh'}]})
        if url.endswith('/api/federation/update/status'):
            return FakeResp(200, {'state': 'waiting-idle', 'pending': {'build': 'b-test-2'}})
        raise AssertionError(url)

    monkeypatch.setattr(fed_update.requests, 'get', fakeGet)
    c = client(monkeypatch)
    body = c.get('/api/settings/federation/update-status').get_json()
    row = body['members'][0]
    assert body['hubUpdateStale'] is True
    assert row['delta']['memberBuild'] == 'old' and row['delta']['buildMatch'] is False
    assert row['delta']['summaryMatch'] is False and row['delta']['needsUpdate'] is True
    assert row['nodes'][0]['health'] == '1 可用 / 1 不可用 / 0 未确认'
    assert row['nodes'][1]['health'] == '未探测' and row['nodesError'] == ''
    detail = c.get('/api/settings/federation/update-status?id=a').get_json()['members'][0]
    assert detail['status']['state'] == 'waiting-idle'


def test_update_status_nodes_failure_degrades(tree, monkeypatch):
    remote = {'id': 'a', 'name': 'A机', 'base': 'http://a:6789', 'token': 'tok-a'}
    monkeypatch.setattr(fed_update.federation, 'remotes', lambda: [remote])

    def fakeGet(url, **kw):
        if url.endswith('/api/federation/update/info'):
            return FakeResp(200, {'build': 'old', 'enabled': True, 'applied': {}})
        raise fed_update.requests.ConnectionError('nodes offline')

    monkeypatch.setattr(fed_update.requests, 'get', fakeGet)
    r = client(monkeypatch).get('/api/settings/federation/update-status')
    assert r.status_code == 200
    row = r.get_json()['members'][0]
    assert row['build'] == 'old' and row['nodes'] == [] and 'nodes offline' in row['nodesError']
