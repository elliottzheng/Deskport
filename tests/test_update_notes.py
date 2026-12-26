# -*- coding: utf-8 -*-
"""更新摘要与缓应用（UPDATE-NOTES）— 校验规则、忙时缓应用、断线接回。"""
import io
import json
import os
import subprocess
import zipfile

import pytest

import config
from modules import tasks_store, update_notes
from modules.federation import update as fed_update
from app import create_app

SUMMARY = {'title': '测试更新批次', 'urgency': 'normal', 'restart': 'web-only',
           'summary': '这是测试用的更新摘要说明', 'changes': ['a']}
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def makeTree(tmp_path, monkeypatch):
    root = tmp_path / 'install'
    root.mkdir()
    (root / 'app.py').write_text('print("v2")\n', encoding='utf-8')
    (root / 'modules').mkdir()
    (root / 'modules' / 'core.py').write_text('X = 2\n', encoding='utf-8')
    (root / 'update-summary.json').write_text(
        json.dumps(SUMMARY, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(fed_update.meta, 'BASE_DIR', str(root))
    monkeypatch.setattr(fed_update.meta, 'BUILD', 'b-test-2')
    monkeypatch.setattr(fed_update.meta, 'COMMIT', 'a' * 40)
    monkeypatch.setattr(fed_update.meta, 'CODEREV', 'a' * 40)
    monkeypatch.setattr(fed_update.meta, 'DIRTY', False)
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path / 'state'))
    return root


def client(monkeypatch):
    app, _sock = create_app()
    app.config.update(TESTING=True)
    c = app.test_client()
    with c.session_transaction() as sess:
        sess['authenticated'] = True
    return c


def pushBundle(c, build='b-test-2', urgency='normal'):
    path, build, sha = fed_update.buildBundle(force=True)
    with open(path, 'rb') as fh:
        return c.post('/api/federation/update',
                      data={'build': build, 'sha256': sha,
                            'urgency': urgency, 'title': SUMMARY['title'],
                            'summaryText': SUMMARY['summary'],
                            'file': (io.BytesIO(fh.read()), 'bundle.zip')},
                      content_type='multipart/form-data')


# ---------------------------------------------------------------- 校验规则

def test_validate_passes_well_formed():
    assert update_notes.validate(dict(SUMMARY)) == ''


def test_validate_rejects_missing_or_wrong():
    assert 'JSON 对象' in update_notes.validate(None)
    assert 'title' in update_notes.validate({**SUMMARY, 'title': ''})
    assert 'urgency' in update_notes.validate({**SUMMARY, 'urgency': '随便'})
    assert 'restart' in update_notes.validate({**SUMMARY, 'restart': '半身'})
    assert 'changes' in update_notes.validate({**SUMMARY, 'changes': []})
    assert 'summary' in update_notes.validate({**SUMMARY, 'summary': '短'})
    assert 'build' in update_notes.validate({**SUMMARY, 'build': 42})


@pytest.mark.parametrize('bound,stale', [('b-test-2', False), ('', True), ('old-build', True)])
def test_current_summary_build_states(tmp_path, monkeypatch, bound, stale):
    root = makeTree(tmp_path, monkeypatch)
    (root / 'update-summary.json').write_text(
        json.dumps({**SUMMARY, 'build': bound}, ensure_ascii=False), encoding='utf-8')
    got = update_notes.currentSummary()
    assert got['build'] == 'b-test-2'
    assert got['summaryBuild'] == bound
    assert got['summaryStale'] is stale
    assert bool(got['summaryReason']) is stale
    if stale:
        assert 'build' in got['summaryReason']


def test_pending_from_form_defaults_and_caps():
    p = update_notes.pendingFromForm({}, 'b1')
    assert p == {'build': 'b1', 'commit': '', 'dirty': False, 'title': '',
                 'urgency': 'normal', 'restart': 'web-only', 'summaryText': ''}
    long = 'x' * 900
    p2 = update_notes.pendingFromForm(
        {'urgency': 'CRITICAL', 'title': long, 'summaryText': long}, 'b2')
    assert p2['urgency'] == 'critical'          # 大写收敛
    assert len(p2['title']) == 200 and len(p2['summaryText']) == 600
    p3 = update_notes.pendingFromForm({}, 'b3', 'c' * 40, True)
    assert p3['commit'] == 'c' * 40 and p3['dirty'] is True


def test_validator_tool_rejects_missing(tmp_path, capsys):
    import sys
    from tools import check_update_summary as gate
    assert gate.main([None, str(tmp_path / 'nope.json')]) == 1
    bad = tmp_path / 'bad.json'
    bad.write_text(json.dumps({**SUMMARY, 'urgency': '随便'}), encoding='utf-8')
    assert gate.main([None, str(bad)]) == 1
    good = tmp_path / 'good.json'
    good.write_text(json.dumps(SUMMARY, ensure_ascii=False), encoding='utf-8')
    assert gate.main([None, str(good)]) == 0


def test_validator_tool_build_states(tmp_path, capsys):
    from tools import check_update_summary as gate
    path = tmp_path / 'summary.json'
    path.write_text(json.dumps({**SUMMARY, 'build': 'b-test-2'}, ensure_ascii=False), encoding='utf-8')
    assert gate.main([None, str(path)], expectedBuild='b-test-2') == 0
    assert 'build: b-test-2' in capsys.readouterr().out
    path.write_text(json.dumps({**SUMMARY, 'build': ''}, ensure_ascii=False), encoding='utf-8')
    assert gate.main([None, str(path)]) == 0
    assert '未绑定 build' in capsys.readouterr().out
    assert gate.main([None, str(path)], expectedBuild='b-test-2') == 1
    path.write_text(json.dumps({**SUMMARY, 'build': 'old'}, ensure_ascii=False), encoding='utf-8')
    assert gate.main([None, str(path)], expectedBuild='b-test-2') == 1
    assert '不匹配' in capsys.readouterr().out


def test_deploy_summary_build_writer(tmp_path):
    script = open(os.path.join(REPO, 'deploy.ps1'), encoding='utf-8').read()
    start = script.index('function Update-SummaryBuild')
    end = script.index('\n# 代理/部署进程', start)
    path = tmp_path / 'update-summary.json'
    path.write_text(json.dumps({**SUMMARY, 'build': ''}, ensure_ascii=False), encoding='utf-8')
    command = script[start:end] + '\nif (-not (Update-SummaryBuild $env:WP_SUMMARY_PATH $env:WP_BUILD)) { exit 3 }'
    env = dict(os.environ, WP_SUMMARY_PATH=str(path), WP_BUILD='20261219-120000')
    res = subprocess.run(['powershell', '-NoProfile', '-Command', command],
                         capture_output=True, text=True, timeout=30, env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    raw = path.read_bytes()
    assert raw.startswith(b'{') and not raw.startswith(b'\xef\xbb\xbf')
    got = json.loads(raw.decode('utf-8'))
    assert got['build'] == '20261219-120000' and got['title'] == SUMMARY['title']


# ---------------------------------------------------------------- 忙时缓应用

@pytest.fixture
def env(tmp_path, monkeypatch):
    makeTree(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(update_notes, 'enabled', lambda: True)
    monkeypatch.setattr(update_notes, 'runHelper',
                        lambda path, build: calls.append(build)
                        or (type('P', (), {'pid': 7})(), ''))
    c = client(monkeypatch)
    return {'c': c, 'calls': calls, 'tmp': tmp_path, 'monkeypatch': monkeypatch}


def test_busy_normal_defers_and_second_push_is_409(env, monkeypatch):
    monkeypatch.setattr(update_notes, 'inflightCount', lambda: 2)
    r = pushBundle(env['c'])
    assert r.status_code == 202
    body = r.get_json()
    assert body['deferred'] is True and body['build'] == 'b-test-2'
    assert env['calls'] == []                       # 没有立刻应用
    st = update_notes.readStatus()
    assert st['state'] == 'waiting-idle'
    assert st['pending']['urgency'] == 'normal'
    # 重复推不要把等空闲的包顶掉
    r2 = pushBundle(env['c'])
    assert r2.status_code == 409


def test_critical_interrupts_busy(env, monkeypatch):
    monkeypatch.setattr(update_notes, 'inflightCount', lambda: 5)
    r = pushBundle(env['c'], urgency='critical')
    assert r.status_code == 202
    assert r.get_json().get('deferred') is None
    assert env['calls'] == ['b-test-2']             # critical 立即打断应用


def test_idle_applies_immediately(env, monkeypatch):
    monkeypatch.setattr(update_notes, 'inflightCount', lambda: 0)
    r = pushBundle(env['c'])
    assert r.status_code == 202
    assert env['calls'] == ['b-test-2']


def test_stale_running_does_not_block(env, monkeypatch):
    """反馈 f5f8cb8e：内存 running 里的陈旧条目不能让更新永远等空闲。

    判忙口径改看「在飞回合」（status=running 且有活客户端）；runningCount
    残留 >0 也不影响。"""
    monkeypatch.setattr(update_notes, 'inflightCount', lambda: 0)
    monkeypatch.setattr(tasks_store.repo, 'runningCount', lambda: 3)   # 陈旧残留
    r = pushBundle(env['c'])
    assert r.status_code == 202
    assert env['calls'] == ['b-test-2']


def test_watch_idle_waits_until_free(env, monkeypatch):
    monkeypatch.setattr(update_notes, 'IDLE_POLL_SECONDS', 0.05)
    counts = iter([2, 2, 0])
    monkeypatch.setattr(update_notes, 'inflightCount', lambda: next(counts))
    update_notes.writeStatus(state='waiting-idle',
                             pending={'build': 'b-test-2'})
    zipPath = os.path.join(update_notes.updDir(), 'incoming.zip')
    with zipfile.ZipFile(zipPath, 'w') as z:
        z.writestr('_manifest.json', json.dumps({'build': 'b-test-2'}))
    update_notes.watchIdle('b-test-2')
    assert env['calls'] == ['b-test-2']
    assert update_notes.readStatus()['state'] == 'running'


def test_resume_after_restart(env, monkeypatch):
    import time
    monkeypatch.setattr(update_notes, 'IDLE_POLL_SECONDS', 0.05)
    monkeypatch.setattr(update_notes, 'inflightCount', lambda: 0)
    update_notes.writeStatus(state='waiting-idle',
                             pending={'build': 'b-test-2'})
    zipPath = os.path.join(update_notes.updDir(), 'incoming.zip')
    with zipfile.ZipFile(zipPath, 'w') as z:
        z.writestr('_manifest.json', json.dumps({'build': 'b-test-2'}))
    update_notes.resumeIfWaiting()                  # 起线程异步应用
    for _ in range(50):                             # 等线程跑完（最长 2.5s）
        if env['calls']:
            break
        time.sleep(0.05)
    assert env['calls'] == ['b-test-2']             # web 重启后接回

    # 没有等待中的更新 → 不动作
    update_notes.writeStatus(state='applied')
    update_notes.resumeIfWaiting()
    assert len(env['calls']) == 1


# ---------------------------------------------------------------- 端点

def test_info_carries_applied_and_pending(env, monkeypatch):
    update_notes.writeStatus(pending={'build': 'next', 'urgency': 'normal'})
    r = env['c'].get('/api/federation/update/info')
    assert r.status_code == 200
    data = r.get_json()
    assert data['applied']['title'] == '测试更新批次'
    assert data['pending']['build'] == 'next'
    assert data['commit'] == 'a' * 40 and data['codeRev'] == 'a' * 40
    assert data['dirty'] is False


def test_member_status_still_served(env):
    r = env['c'].get('/api/federation/update/status')
    assert r.status_code == 200
    body = r.get_json()
    assert body['build'] == 'b-test-2'
    assert body['commit'] == 'a' * 40 and body['codeRev'] == 'a' * 40
    assert body['dirty'] is False


def test_received_bundle_pending_carries_manifest_commit(env):
    r = pushBundle(env['c'])
    assert r.status_code == 202
    body = r.get_json()
    assert body['commit'] == 'a' * 40 and body['codeRev'] == 'a' * 40
    assert body['dirty'] is False
    assert update_notes.readStatus()['pending']['commit'] == 'a' * 40
