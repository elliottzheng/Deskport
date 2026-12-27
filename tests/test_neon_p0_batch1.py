# -*- coding: utf-8 -*-
"""Batch 1 (P0-A 僵尸续接根治 + P0-B 空间三连止血) 回归测试。"""
import gzip
import json
import os
import time
import zipfile

import config
from modules import (agent_nodes, disk_hygiene, events, leads_inbox,
                     task_health, task_permission, task_policy,
                     task_resume_guard, tasks_api, tasks_runner,
                     tasks_store)
from modules.federation import member as fed_member


def _make_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    monkeypatch.setattr(config, 'statePath', lambda name: str(tmp_path / name))
    monkeypatch.setattr(config, 'load', lambda: {'autoResumeAfterRestart': True})
    repo = tasks_store.TaskRepository(str(tmp_path / 'agent_tasks.json'), str(tmp_path / 'agent_logs'))
    monkeypatch.setattr(tasks_store, 'repo', repo)
    monkeypatch.setattr(task_health, '_startedAt', 0.0)
    monkeypatch.setattr(leads_inbox, 'emit', lambda *a, **kw: None)
    return repo


# ---------------- P0-A: 僵尸续接根治 ----------------

def test_waiting_never_marked_restart_and_never_auto_resumed(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch)
    now = time.time()
    raw = {
        't_wait': {'id': 't_wait', 'status': 'waiting', 'sessionId': 's1',
                   'mode': 'auto', 'lastActiveAt': now - 60, 'createdAt': now - 120},
        't_run': {'id': 't_run', 'status': 'running', 'sessionId': 's2',
                  'mode': 'auto', 'lastActiveAt': now - 60, 'createdAt': now - 120},
        't_closed': {'id': 't_closed', 'status': 'closed', 'sessionId': 's3',
                     'pausedBy': 'restart', 'lastActiveAt': now - 60},
    }
    (tmp_path / 'agent_tasks.json').write_text(json.dumps(raw), encoding='utf-8')
    repo.load()
    assert repo.get('t_wait')['status'] == 'paused'
    assert repo.get('t_wait')['pausedBy'] == ''
    assert repo.get('t_wait')['restartPrevStatus'] == 'waiting'
    assert repo.get('t_run')['status'] == 'paused'
    assert repo.get('t_run')['pausedBy'] == 'restart'
    assert repo.get('t_closed')['pausedBy'] == ''   # 历史终态残留被启动清洗

    resumed = []
    monkeypatch.setattr(tasks_runner, '_resumeWithMessage',
                        lambda task, text: resumed.append((task['id'], text)))
    task_health._autoResume(now)
    assert [tid for tid, _ in resumed] == ['t_run']
    audit = events.recent(20)
    assert any(e['action'] == 'agent.task.auto_resume'
               and 'originTask=t_run' in e['detail']
               and 'idleHours=' in e['detail'] for e in audit)


def test_tiered_auto_resume_normal_readonly_pending_and_config(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch)
    now = time.time()
    raw = {
        't_fresh': {'id': 't_fresh', 'status': 'paused', 'pausedBy': 'restart',
                    'restartPrevStatus': 'running', 'sessionId': 's1', 'mode': 'auto',
                    'lastActiveAt': now - 1800},                # 0.5h -> normal
        't_mid': {'id': 't_mid', 'status': 'paused', 'pausedBy': 'restart',
                  'restartPrevStatus': 'running', 'sessionId': 's2', 'mode': 'yolo',
                  'lastActiveAt': now - 5 * 3600},              # 5h -> readonly
        't_stale': {'id': 't_stale', 'status': 'paused', 'pausedBy': 'restart',
                    'restartPrevStatus': 'running', 'sessionId': 's3', 'mode': 'auto',
                    'lastActiveAt': now - 30 * 3600},           # 30h -> pending
        't_manual': {'id': 't_manual', 'status': 'paused', 'pausedBy': '',
                     'sessionId': 's4', 'mode': 'auto',
                     'lastActiveAt': now - 10 * 3600},          # 手动暂停不续
    }
    (tmp_path / 'agent_tasks.json').write_text(json.dumps(raw), encoding='utf-8')
    repo.load()
    resumed = []
    monkeypatch.setattr(tasks_runner, '_resumeWithMessage',
                        lambda task, text: resumed.append((
                            task['id'], task.get('_resumeGuard'),
                            task.get('_resumeSkipDrain'), task.get('_wakeSource'), text)))
    task_health._autoResume(now)
    by_id = {tid: (g, sd, ws, txt) for tid, g, sd, ws, txt in resumed}
    assert set(by_id.keys()) == {'t_fresh', 't_mid'}
    assert by_id['t_fresh'][0] in (None, '')
    assert by_id['t_fresh'][2] == 'auto-resume'
    assert by_id['t_mid'][0] == 'readonly'
    assert by_id['t_mid'][1] is True
    assert by_id['t_mid'][2] == 'auto-resume'
    assert '只读汇报轮' in by_id['t_mid'][3]
    stale = repo.get('t_stale')
    assert stale['pausedBy'] == ''
    assert stale['resumePendingConfirm'] is True
    assert stale['resumePendingIdleHours'] >= 29.9
    # 关闭开关时不续接
    monkeypatch.setattr(config, 'load', lambda: {'autoResumeEnabled': False})
    assert task_resume_guard.enabled() is False


def test_readonly_guard_hard_denies_write_exec_submit_and_forces_default_mode(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch)
    # 1) task_policy 顶层硬 deny（绝不返回 ask），即使 default=allow / allowCommands=['.*']
    permissive = {'resumeGuard': 'readonly', 'default': 'allow',
                  'allowCommands': ['.*'], 'allowPaths': [str(tmp_path)]}
    assert task_policy.evaluate(permissive, 'execute', 'Shell', {'command': 'ls'}) == ('deny', 'resume-guard:readonly')
    assert task_policy.evaluate(permissive, 'edit', 'Write', {'path': str(tmp_path / 'a.py')}) == ('deny', 'resume-guard:readonly')
    assert task_policy.evaluate(permissive, 'other', 'TodoWrite', {}) == ('deny', 'resume-guard:readonly')
    assert task_policy.evaluate(permissive, 'read', 'Read', {'path': str(tmp_path / 'a.py')}) == ('allow', 'resume-guard:readonly')

    # 2) task_permission 在 mode=auto/空 policy 下同样硬拒 submit_result 与 exec
    task = {'id': 't_ro', 'status': 'running', 'mode': 'auto', 'policy': {},
            'workspace': str(tmp_path), '_resumeGuard': 'readonly', 'events': [], 'seq': 0}
    repo.tasks['t_ro'] = task
    opts = [{'optionId': 'ok1', 'name': 'Allow', 'kind': 'allow_once'}]
    assert task_permission.handleAcpPermission(
        task, {}, {'toolCall': {'title': task_permission.SUBMIT_TOOL_TITLE, 'toolCallId': 'c1'},
                   'options': opts}, 'r1') is None
    assert task_permission.handleAcpPermission(
        task, {}, {'toolCall': {'title': 'Shell', 'kind': 'execute', 'toolCallId': 'c2',
                                'rawInput': {'command': 'pytest'}}, 'options': opts}, 'r2') is None
    assert task_permission.handleAcpPermission(
        task, {}, {'toolCall': {'title': 'Read', 'kind': 'read', 'toolCallId': 'c3',
                                'rawInput': {'path': 'a.py'}}, 'options': opts}, 'r3') == 'ok1'

    # 3) _sessionThread 对 auto/yolo 强制降 mode='default' + set_mode('default') + 不 drain 旧队列
    captured = {}
    class FakeClient:
        def __init__(self, cwd, on_update=None, on_permission=None, mode='auto', prompt_timeout=0):
            captured['init_mode'] = mode
            self.modes = []
        def set_mode(self, m):
            self.modes.append(m)
            captured['set_mode'] = m
        def start(self, session_id=None):
            return 'sid-1'
        def prompt(self, text):
            captured['prompt'] = text
        def close(self):
            pass

    drained = []
    monkeypatch.setattr(tasks_runner, '_drainQueuedMessages', lambda t, c: drained.append(True))
    monkeypatch.setattr(tasks_runner, '_promptOnce', lambda t, c, txt: captured.setdefault('prompted', txt) or True)
    t2 = {'id': 't_ro2', 'status': 'queued', 'mode': 'yolo', 'sessionId': 'sid-1',
          'workspace': str(tmp_path), '_resumeGuard': 'readonly', '_resumeSkipDrain': True,
          '_wakeSource': 'auto-resume', 'messageQueue': [{'id': 'm1', 'text': 'old cmd'}],
          'events': [], 'seq': 0, 'closedByUser': False}
    repo.tasks['t_ro2'] = t2
    # 端到端验证 _sessionThread 强降 yolo -> default + set_mode('default') + 不 drain 旧队列
    monkeypatch.setattr(tasks_runner.session_adopt, 'clearOrphanTurn', lambda c, t: None)
    monkeypatch.setattr(tasks_runner.session_adopt, 'startSession', lambda c, t: 'sid-1')
    def stop_prompt(t, c, txt):
        captured['woke'] = txt
        t['closedByUser'] = True
        ag = repo.agentOf(t['id'])
        if ag:
            ag['queue'].put({'type': 'close'})
        return True
    monkeypatch.setattr(tasks_runner, '_promptOnce', stop_prompt)
    tasks_runner._sessionThread(t2, [], resume=True, firstMessage='readonly summary', clientFactory=FakeClient)
    assert captured['init_mode'] == 'default'
    assert captured['set_mode'] == 'default'
    assert drained == []
    assert captured['woke'] == 'readonly summary'
    assert t2['_resumeGuard'] == '' and t2['_resumeSkipDrain'] is False

    # 4) RemoteAcpClient.start 透传 wakeSource
    sent = {}
    monkeypatch.setattr(agent_nodes, 'findNode', lambda n: {'name': n, 'url': 'http://127.0.0.1:9'})
    def fake_req(node, method, path, payload=None, timeout=30):
        sent['payload'] = payload
        return 200, {'sid': 'n1', 'kimiSessionId': 'k1'}
    monkeypatch.setattr(agent_nodes, 'nodeRequest', fake_req)
    rc = agent_nodes.RemoteAcpClient('nodeA', str(tmp_path), mode='default')
    rc.wake_source = 'auto-resume'
    monkeypatch.setattr(rc, '_streamLoop', lambda: None)
    rc.start('k1')
    assert sent['payload']['wakeSource'] == 'auto-resume'

    # 5) closeTaskCore 清理 pausedBy 与 resumePendingConfirm
    t3 = {'id': 't_cl', 'status': 'paused', 'pausedBy': 'restart',
          'resumePendingConfirm': True, 'events': [], 'seq': 0}
    repo.tasks['t_cl'] = t3
    tasks_api.closeTaskCore(t3)
    assert t3['pausedBy'] == '' and t3['resumePendingConfirm'] is False


# ---------------- P0-B: 空间三连止血 ----------------

def test_fed_apply_prunes_old_backups_and_staging_keep_2(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location('fed_apply', os.path.join(os.path.dirname(__file__), '..', 'tools', 'fed_apply.py'))
    fed_apply = importlib.util.module_from_spec(spec); spec.loader.exec_module(fed_apply)
    upd = tmp_path / 'fed-update'
    upd.mkdir()
    now = time.time()
    for i in range(6):
        b = upd / f'backup-20261226-00000{i}'
        s = upd / f'staging-20261226-00000{i}'
        b.mkdir(); (b / 'f.txt').write_text('x')
        s.mkdir(); (s / 'f.txt').write_text('x')
        os.utime(b, (now - (10 - i) * 60, now - (10 - i) * 60))
        os.utime(s, (now - (10 - i) * 60, now - (10 - i) * 60))
    removed = fed_apply.pruneOldDirs(str(upd), keep=fed_apply.STAGING_KEEP)
    assert len(removed) == 8
    assert sorted(os.listdir(upd)) == [
        'backup-20261226-000004', 'backup-20261226-000005',
        'staging-20261226-000004', 'staging-20261226-000005',
    ]


def test_node_logging_rotates_and_prunes_old_backups(tmp_path):
    from agent_node import node_logging
    log_path = tmp_path / 'node.log'
    h = node_logging.setupRotatingLog(str(log_path), max_bytes=1024, backup_count=2,
                                      max_days=14, redirect_stdio=False)
    try:
        stream = node_logging._RotatingStream(h)
        for i in range(80):
            stream.write('line %03d ' % i + 'x' * 60 + '\n')
        stream.flush()
    finally:
        h.close()
    assert (tmp_path / 'node.log').is_file()
    assert (tmp_path / 'node.log.1').is_file()
    assert not (tmp_path / 'node.log.3').exists()   # backup_count=2 上限生效
    # 模拟 20 天前的旧轮转日志被按天数清理，主日志保留
    old_ts = time.time() - 20 * 86400
    os.utime(tmp_path / 'node.log.1', (old_ts, old_ts))
    removed = node_logging.pruneOldLogs(str(log_path), max_days=14)
    assert 'node.log.1' in removed
    assert (tmp_path / 'node.log').is_file()


def test_federation_member_skips_audit_on_get_200(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'statePath', lambda name: str(tmp_path / name))
    class FakeResp:
        def __init__(self, code):
            self.status_code = code
        def get_json(self):
            return {'ok': True}
    class FakeClient:
        def __init__(self, code):
            self._code = code
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def open(self, path, method='GET', json=None, headers=None):
            return FakeResp(self._code)
    class FakeApp:
        def __init__(self, code):
            self._code = code
        def test_client(self):
            return FakeClient(self._code)

    fed_member._task_call({'method': 'GET', 'path': '/api/tasks/abc'}, 'hub', app=FakeApp(200))
    assert events.recent(10) == []   # GET 200 不再刷屏
    fed_member._task_call({'method': 'POST', 'path': '/api/tasks/abc/close'}, 'hub', app=FakeApp(200))
    fed_member._task_call({'method': 'GET', 'path': '/api/tasks/missing'}, 'hub', app=FakeApp(404))
    logged = events.recent(10)
    assert len(logged) == 2
    assert 'POST /api/tasks/abc/close -> 200' in logged[0]['detail']
    assert 'GET /api/tasks/missing -> 404' in logged[1]['detail']


def test_disk_hygiene_cleans_safely_and_never_touches_plugins_or_bak(tmp_path):
    now = time.time()
    # plugins/office + 50MB bak 必须原封不动
    p_office = tmp_path / 'plugins' / 'office'
    p_office.mkdir(parents=True)
    (p_office / 'keep.bin').write_bytes(b'P' * 2048)
    bak = tmp_path / 'agent_tasks.json.pre-migration-20261115.bak'
    bak.write_bytes(b'B' * 1024)
    # 孤儿 .tmp
    orphan = tmp_path / '.tasks-old.tmp'
    orphan.write_text('')
    os.utime(orphan, (now - 10 * 86400, now - 10 * 86400))
    # agent_logs: 活跃不删、10d 大文件压缩、40d 删除
    alog = tmp_path / 'agent_logs'
    alog.mkdir()
    (alog / 'active.jsonl').write_bytes(b'A' * 2000)
    os.utime(alog / 'active.jsonl', (now - 40 * 86400, now - 40 * 86400))
    big_old = alog / 'done10d.jsonl'
    big_old.write_bytes(b'X' * (1100 * 1024))
    os.utime(big_old, (now - 10 * 86400, now - 10 * 86400))
    ancient = alog / 'done40d.jsonl'
    ancient.write_bytes(b'Y' * 500)
    os.utime(ancient, (now - 40 * 86400, now - 40 * 86400))
    # fed-update: 4 个旧 bundle + 4 个 backup
    fupd = tmp_path / 'fed-update'
    fupd.mkdir()
    for i in range(4):
        zp = fupd / f'bundle-2026122{i}.zip'
        with zipfile.ZipFile(zp, 'w') as z:
            z.writestr('a.txt', '1')
        os.utime(zp, (now - (10 - i) * 3600, now - (10 - i) * 3600))
        bd = fupd / f'backup-2026122{i}'
        bd.mkdir(); (bd / 'x').write_text('1')
        os.utime(bd, (now - (10 - i) * 3600, now - (10 - i) * 3600))

    usage = disk_hygiene.diskUsage(str(tmp_path))
    assert 'office' in usage['plugins'] and usage['plugins']['office']['bytes'] == 2048
    assert len(usage['untouched']) == 1

    tasks = {
        'active': {'id': 'active', 'status': 'running'},
        'done10d': {'id': 'done10d', 'status': 'closed', 'endedAt': now - 10 * 86400},
        'done40d': {'id': 'done40d', 'status': 'closed', 'endedAt': now - 40 * 86400},
    }
    res = disk_hygiene.runOnce(str(tmp_path), tasks_by_id=tasks,
                               current_build='20261223', dry_run=False, now=now)
    assert res['pluginsUntouched'] is True
    assert (p_office / 'keep.bin').is_file()
    assert bak.is_file()
    assert not orphan.exists()
    assert (alog / 'active.jsonl').is_file()
    assert not big_old.exists() and (alog / 'done10d.jsonl.gz').is_file()
    with gzip.open(alog / 'done10d.jsonl.gz', 'rb') as f:
        assert len(f.read()) == 1100 * 1024
    assert not ancient.exists()
    assert 'bundle-20261220.zip' in res['fedUpdate']['removed']
    assert (fupd / 'bundle-20261223.zip').is_file()