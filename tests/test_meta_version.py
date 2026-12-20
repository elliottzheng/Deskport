# -*- coding: utf-8 -*-
"""版本元数据：build/commit 分离、新旧文件兼容与 git 权威性。"""
import json
import os
import subprocess

import pytest
from flask import Flask

import config
from modules import meta


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], check=True,
                          capture_output=True, text=True, timeout=20).stdout.strip()


def makeRepo(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    git(root, 'init', '-q')
    (root / '.gitignore').write_text('.deploy-version\n', encoding='utf-8')
    (root / 'app.py').write_text('print(1)\n', encoding='utf-8')
    git(root, 'add', '.gitignore', 'app.py')
    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
        'commit', '-qm', 'base')
    return root, git(root, 'rev-parse', 'HEAD')


def writeMeta(root, value):
    (root / '.deploy-version').write_text(value, encoding='utf-8')


def test_new_deploy_json_is_parsed(tmp_path):
    writeMeta(tmp_path, json.dumps({'build': '20261219-101500',
                                   'commit': 'a' * 40, 'dirty': True}))
    assert meta.versionInfo(str(tmp_path)) == {
        'build': '20261219-101500', 'commit': 'a' * 40,
        'codeRev': 'a' * 40 + '-dirty', 'dirty': True}


def test_old_timestamp_is_build_only(tmp_path):
    writeMeta(tmp_path, '20261125-165751\n')
    assert meta.versionInfo(str(tmp_path)) == {
        'build': '20261125-165751', 'commit': '', 'codeRev': '', 'dirty': False}


def test_missing_file_falls_back_to_app_mtime(tmp_path):
    app = tmp_path / 'app.py'
    app.write_text('print(1)\n', encoding='utf-8')
    os.utime(app, (100, 100))
    assert meta.versionInfo(str(tmp_path)) == {
        'build': '100', 'commit': '', 'codeRev': '', 'dirty': False}


def test_git_head_overrides_stale_deploy_file(tmp_path):
    root, commit = makeRepo(tmp_path)
    writeMeta(root, '20261125-165751')
    assert meta.versionInfo(str(root)) == {
        'build': '20261125-165751', 'commit': commit, 'codeRev': commit, 'dirty': False}


def test_git_head_overrides_new_deploy_commit_and_marks_dirty(tmp_path, monkeypatch):
    root, commit = makeRepo(tmp_path)
    writeMeta(root, json.dumps({'build': '20261219-101500',
                                'commit': 'b' * 40, 'dirty': False}))
    (root / 'app.py').write_text('print(2)\n', encoding='utf-8')
    monkeypatch.setattr(meta, 'STARTED_AT', 1234)
    assert meta.versionInfo(str(root)) == {
        'build': '20261219-101500', 'commit': commit,
        'codeRev': commit + '-dirty', 'dirty': True}


def test_git_repo_without_deploy_file_uses_short_commit_build(tmp_path):
    root, commit = makeRepo(tmp_path)
    assert meta.versionInfo(str(root)) == {
        'build': commit[:7], 'commit': commit, 'codeRev': commit, 'dirty': False}


def test_git_worktree_git_file_is_detected(tmp_path):
    root, commit = makeRepo(tmp_path)
    worktree = tmp_path / 'linked'
    git(root, 'worktree', 'add', '--detach', str(worktree), commit)
    assert (worktree / '.git').is_file()
    assert meta.versionInfo(str(worktree))['commit'] == commit


def test_deploy_ps1_writes_json_metadata(tmp_path):
    root, commit = makeRepo(tmp_path)
    script = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'deploy.ps1')
    out = tmp_path / '.deploy-version'
    command = r'''
$tokens=$null; $errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($env:TEST_DEPLOY_SCRIPT,[ref]$tokens,[ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
$names=@('Get-CodeVersion','Write-DeployVersion')
$funcs=$ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $names -contains $n.Name},$true)
foreach ($f in $funcs) { Invoke-Expression ($f.Extent.Text) }
$v=Get-CodeVersion $env:TEST_DEPLOY_REPO
Write-DeployVersion $env:TEST_DEPLOY_OUT '20261219-101500' $v
'''
    env = dict(os.environ, TEST_DEPLOY_SCRIPT=script, TEST_DEPLOY_REPO=str(root),
               TEST_DEPLOY_OUT=str(out))
    subprocess.run(['powershell', '-NoProfile', '-Command', command], check=True,
                   capture_output=True, text=True, timeout=30, env=env)
    assert json.loads(out.read_text(encoding='utf-8')) == {
        'build': '20261219-101500', 'commit': commit, 'dirty': False}
    (root / 'app.py').write_text('print(2)\n', encoding='utf-8')
    subprocess.run(['powershell', '-NoProfile', '-Command', command], check=True,
                   capture_output=True, text=True, timeout=30, env=env)
    assert json.loads(out.read_text(encoding='utf-8'))['dirty'] is True


@pytest.mark.parametrize('member,relation', [
    ({'build': '20261219-200000', 'commit': 'a' * 40}, 'same'),
    ({'build': '20261218-200000', 'commit': 'b' * 40}, 'behind'),
    ({'build': '20261220-200000', 'commit': 'b' * 40}, 'ahead'),
    ({'build': '20261219-100000'}, 'same-build'),
    ({'build': '20261218-200000'}, 'behind'),
])
def test_compare_versions_prefers_commit_and_falls_back(member, relation):
    hub = {'build': '20261219-100000', 'commit': 'a' * 40}
    assert meta.compareVersions(hub, member)['relation'] == relation


def test_compare_versions_same_code_different_build_label():
    result = meta.compareVersions(
        {'build': '20261219-100000', 'commit': 'a' * 40},
        {'build': '20261219-200000', 'commit': 'a' * 40})
    assert result == {'relation': 'same', 'label': '同代码（构建戳不同）'}


def test_version_and_diagnostics_expose_code_version(tmp_path, monkeypatch):
    app = Flask(__name__)
    monkeypatch.setattr(meta, 'BUILD', 'build-1')
    monkeypatch.setattr(meta, 'COMMIT', 'c' * 40)
    monkeypatch.setattr(meta, 'CODEREV', 'c' * 40 + '-dirty')
    monkeypatch.setattr(meta, 'DIRTY', True)
    monkeypatch.setattr(meta, '_daemons', lambda: {})
    monkeypatch.setattr(meta, '_ports', lambda: [])
    monkeypatch.setattr(meta.internal_api, 'health', lambda kind, timeout=1.5: {})
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    meta.register(app)
    client = app.test_client()
    for route in ('/api/version', '/api/diagnostics'):
        body = client.get(route).get_json()
        assert body['build'] == 'build-1'
        assert body['commit'] == 'c' * 40
        assert body['codeRev'] == 'c' * 40 + '-dirty'
        assert body['dirty'] is True
