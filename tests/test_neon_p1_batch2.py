# -*- coding: utf-8 -*-
"""Neon Batch 2 (P1 台账与积压治理) 回归测试。

覆盖：
1. waitingReason 子态拆语义（不加顶层 completed）+ stateOf 未知状态不回退 QUEUED；
2. 终态冷归档（>30d / >300 溢出、先写后删故障不丢、幂等可查）；
3. 自动归档巡检（delivered>7d 含 24h 预告 / idle waiting>14d / paused>30d、四类豁免、dryRun）；
4. GET /api/tasks 分页/过滤/total/statusCounts/截断强提示 + bulk-close 默认 dryRun；
5. disk_hygiene API（/api/tasks/disk-usage & /disk-hygiene + /api/system/*）与受保护资产不删；
6. CLI task-list 分页过滤与截断强提示、task-bulk-close / task-archive / disk-usage / disk-hygiene。
"""
import importlib.util
import io
import json
import os
import time



def _isolate(monkeypatch, tmp_path):
    import config
    from modules import events, leads_inbox, state_owner, task_archive
    from modules import tasks_store as store

    state_dir = tmp_path / 'state'
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = state_dir / 'config.json'
    cfg_path.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(config, 'CONFIG_PATH', str(cfg_path))
    monkeypatch.setattr(config, 'stateDir', lambda: str(state_dir), raising=False)
    monkeypatch.setattr(config, 'statePath', lambda name: str(state_dir / name))
    monkeypatch.setattr(state_owner, 'writable', lambda: True)
    monkeypatch.setattr(state_owner, 'ensureWritable', lambda *_a, **_kw: None)
    monkeypatch.setattr(state_owner, 'adopt', lambda: True)

    tasks_dir = state_dir / 'agent_tasks'
    tasks_dir.mkdir(exist_ok=True)
    log_dir = state_dir / 'agent_logs'
    log_dir.mkdir(exist_ok=True)
    repo = store.TaskRepository(str(state_dir / 'agent_tasks.json'), str(log_dir))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'storePath', lambda: str(state_dir / 'agent_tasks.json'))
    monkeypatch.setattr(store, 'logDir', lambda: str(log_dir))
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tasks_dir))
    repo.loaded = True

    audits = []
    monkeypatch.setattr(events, 'log', lambda act, actor, status, detail='', ip='', **kw: audits.append((act, actor, status, detail)))
    inbox = []
    monkeypatch.setattr(leads_inbox, 'emit', lambda task, kind, text, **kw: inbox.append((task.get('id'), kind, text)))
    monkeypatch.setattr(task_archive, '_activeWorkitemIds', lambda: set())
    return state_dir, repo, audits, inbox


def _mkTask(tid, status='waiting', age_days=0.0, now=None, **extra):
    now = float(now if now is not None else time.time())
    ts = now - age_days * 86400.0
    t = {
        'id': tid, 'title': 'task-' + tid, 'status': status,
        'createdAt': ts, 'startedAt': ts, 'lastActiveAt': ts,
        'endedAt': ts if status in ('closed', 'failed', 'cancelled') else 0,
        'node': 'local', 'lead': 'lead-1', 'owner': 'tok-1',
        'sessionId': 'sess-' + tid, 'resultCount': 0, 'resultFiles': [],
        'awaitingAnswer': False, 'pendingPermission': '', 'messageQueue': [],
    }
    t.update(extra)
    return t


def test_waiting_reason_and_unknown_state_guard():
    from modules import task_state

    # 不新增顶层 completed
    assert 'completed' not in [s.value for s in task_state.TaskState]
    # 未知状态不回退 QUEUED
    weird = {'id': 't-weird', 'status': 'future_v9_state', 'sessionId': 's1'}
    assert task_state.stateOf(weird) is task_state.TaskState.UNKNOWN
    assert not task_state.canContinue(weird)
    assert not task_state.canResume(weird)
    # 空状态仍默认 QUEUED
    assert task_state.stateOf({'id': 't-empty'}) is task_state.TaskState.QUEUED

    # waitingReason 推导（兼容未写 waitingReason 的旧任务）
    assert task_state.deriveWaitingReason({'status': 'waiting', 'awaitingAnswer': True, 'resultCount': 1}) == 'awaiting_answer'
    assert task_state.deriveWaitingReason({'status': 'waiting', 'pendingPermission': 'req-1'}) == 'awaiting_answer'
    assert task_state.deriveWaitingReason({'status': 'waiting', 'resultCount': 1}) == 'delivered'
    assert task_state.deriveWaitingReason({'status': 'waiting', 'resultFiles': [{'name': 'a.md'}]}) == 'delivered'
    assert task_state.deriveWaitingReason({'status': 'waiting', 'expects': 'impl', 'stopReason': 'end_turn'}) == 'needs_review'
    assert task_state.deriveWaitingReason({'status': 'waiting'}) == 'idle'
    assert task_state.deriveWaitingReason({'status': 'closed', 'resultCount': 1}) == ''


def test_cold_archive_age_overflow_idempotent_and_failure_safe(monkeypatch, tmp_path):
    import config
    from modules import task_archive

    state_dir, repo, audits, _inbox = _isolate(monkeypatch, tmp_path)
    now = 1_800_000_000.0
    # 配置活台账上限 3，冷归档 30 天
    (state_dir / 'config.json').write_text(
        json.dumps({'taskColdArchiveDays': 30, 'taskActiveMaxCount': 3}), encoding='utf-8')
    monkeypatch.setattr(config, 'load', lambda: {'taskColdArchiveDays': 30, 'taskActiveMaxCount': 3})

    # 1 条超 30 天终态 + 2 条较新终态 + 2 条活跃任务 = 5 条（溢出 1 条最旧终态）
    repo.put(_mkTask('old-closed', 'closed', age_days=45, now=now))
    repo.put(_mkTask('new-failed-1', 'failed', age_days=10, now=now))
    repo.put(_mkTask('new-cancel-2', 'cancelled', age_days=2, now=now))
    repo.put(_mkTask('active-1', 'waiting', age_days=1, now=now))
    repo.put(_mkTask('active-2', 'running', age_days=0.1, now=now))
    repo.save()

    # 1) 故障不丢数据：写归档抛异常时活台账必须 100% 保留
    orig_write = task_archive._writeArchiveBucket
    monkeypatch.setattr(task_archive, '_writeArchiveBucket',
                        lambda *_a, **_kw: (_ for _ in ()).throw(OSError('disk full')))
    err_rep = task_archive.coldArchive(now=now, dry_run=False)
    assert err_rep['errors'] and len(err_rep['archivedIds']) == 0
    assert len(repo.tasks) == 5

    # 2) 恢复写入：应归档 old-closed（超30天）+ new-failed-1（活台账>3溢出最旧终态）
    monkeypatch.setattr(task_archive, '_writeArchiveBucket', orig_write)
    rep = task_archive.coldArchive(now=now, dry_run=False)
    assert set(rep['archivedIds']) == {'old-closed', 'new-failed-1'}
    assert set(repo.tasks.keys()) == {'new-cancel-2', 'active-1', 'active-2'}
    assert any(a[0] == 'agent.task.cold_archive' for a in audits)

    # 3) 可查与幂等
    qres = task_archive.listArchived()
    assert qres['total'] == 2
    assert {t['id'] for t in qres['tasks']} == {'old-closed', 'new-failed-1'}
    assert task_archive.getArchived('old-closed')['status'] == 'closed'
    # 再次运行应幂等无新增
    rep2 = task_archive.coldArchive(now=now, dry_run=False)
    assert rep2['selectedCount'] == 0 and task_archive.listArchived()['total'] == 2


def test_auto_archive_notice_exemptions_and_dry_run(monkeypatch, tmp_path):
    from modules import task_archive

    _state_dir, repo, audits, inbox = _isolate(monkeypatch, tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(task_archive, '_activeWorkitemIds', lambda: {'wi-live01'})

    repo.put(_mkTask('deliv-8d', 'waiting', age_days=8.0, now=now, resultCount=1))
    repo.put(_mkTask('idle-15d', 'waiting', age_days=15.0, now=now))
    repo.put(_mkTask('paused-31d', 'paused', age_days=31.0, now=now))
    # 四类豁免
    repo.put(_mkTask('ex-perm', 'paused', age_days=40.0, now=now, pendingPermission='req-9'))
    repo.put(_mkTask('ex-ans', 'waiting', age_days=20.0, now=now, awaitingAnswer=True))
    repo.put(_mkTask('ex-wi', 'waiting', age_days=20.0, now=now, workItemId='wi-live01'))
    repo.put(_mkTask('ex-q', 'waiting', age_days=20.0, now=now, messageQueue=[{'text': 'hi'}]))
    repo.save()

    # dryRun 不落盘不发通知
    dry = task_archive.autoArchiveSweep(now=now, dry_run=True)
    assert dry['dryRun'] is True
    assert [x['id'] for x in dry['warned']] == ['deliv-8d']
    assert {x['id'] for x in dry['closed']} == {'idle-15d', 'paused-31d'}
    assert {x['id'] for x in dry['exempt']} == {'ex-perm', 'ex-ans', 'ex-wi', 'ex-q'}
    assert repo.get('idle-15d')['status'] == 'waiting' and len(inbox) == 0

    # 真实运行第 1 次：deliv-8d 先发 24h 预告不关，idle-15d 与 paused-31d 关闭，四类豁免保持原状
    r1 = task_archive.autoArchiveSweep(now=now, dry_run=False)
    assert [x['id'] for x in r1['warned']] == ['deliv-8d']
    assert repo.get('deliv-8d')['status'] == 'waiting'
    assert repo.get('deliv-8d')['autoArchiveWarnedAt'] == now
    assert len(inbox) == 1 and inbox[0][0] == 'deliv-8d'
    assert repo.get('idle-15d')['status'] == 'closed'
    assert repo.get('paused-31d')['status'] == 'closed'
    for ex_id in ('ex-perm', 'ex-ans', 'ex-wi', 'ex-q'):
        assert repo.get(ex_id)['status'] != 'closed'

    # 12h 后再次运行：deliv-8d 仍在 24h 预告期内，不得关闭
    r2 = task_archive.autoArchiveSweep(now=now + 12 * 3600, dry_run=False)
    assert repo.get('deliv-8d')['status'] == 'waiting'
    assert [x['id'] for x in r2['pendingNotice']] == ['deliv-8d']

    # 25h 后再次运行：deliv-8d 满 24h 预告期，正式关闭并留审计
    r3 = task_archive.autoArchiveSweep(now=now + 25 * 3600, dry_run=False)
    assert [x['id'] for x in r3['closed']] == ['deliv-8d']
    assert repo.get('deliv-8d')['status'] == 'closed'
    assert any(a[0] == 'agent.task.auto_archive_notice' for a in audits)
    assert any(a[0] == 'agent.task.auto_archive' and 'waiting_delivered_expired' in a[3] for a in audits)


def test_api_pagination_status_counts_bulk_close_and_disk_hygiene(monkeypatch, tmp_path):
    import auth
    from app import create_app

    state_dir, repo, _audits, _inbox = _isolate(monkeypatch, tmp_path)
    now = 1_800_000_000.0
    # 建 65 条任务（含 delivered/idle/closed/exempt）
    for i in range(60):
        st = 'waiting' if i < 40 else 'closed'
        extra = {'resultCount': 1} if i < 15 else {}
        repo.put(_mkTask('t%03d' % i, st, age_days=10.0 + i * 0.1, now=now, **extra))
    for i in range(5):
        repo.put(_mkTask('ex%02d' % i, 'waiting', age_days=20.0, now=now, awaitingAnswer=True))
    repo.save()

    # 建受保护文件：plugins/office 与 .pre-migration-*.bak
    office = state_dir / 'plugins' / 'office'
    office.mkdir(parents=True, exist_ok=True)
    (office / 'keep.bin').write_bytes(b'x' * 1024)
    bak = state_dir / 'agent_tasks.json.pre-migration-20261227.bak'
    bak.write_bytes(b'y' * 2048)

    nav = tmp_path / 'nav'
    nav.mkdir()
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(nav))
    monkeypatch.setattr(auth, 'isAuthenticated', lambda: True)
    client = app.test_client()

    # 1) 默认分页：50/65 截断强提示 + 全量 statusCounts
    r = client.get('/api/tasks')
    assert r.status_code == 200
    d = r.get_json()
    assert d['total'] == 65 and d['returned'] == 50 and d['truncated'] is True
    assert '50/65' in d['truncationNotice']
    assert d['statusCounts']['waiting'] == 45 and d['statusCounts']['closed'] == 20
    assert d['waitingReasonCounts']['delivered'] == 15
    assert d['waitingReasonCounts']['awaiting_answer'] == 5

    # 2) offset/limit 翻页与过滤
    r2 = client.get('/api/tasks?limit=20&offset=50')
    d2 = r2.get_json()
    assert d2['returned'] == 15 and d2['truncated'] is False and d2['truncationNotice'] == ''
    r3 = client.get('/api/tasks?status=waiting&waitingReason=delivered')
    d3 = r3.get_json()
    assert d3['total'] == 15 and all(t['waitingReason'] == 'delivered' for t in d3['tasks'])

    # 3) bulk-close 默认 dryRun=True 不改状态；dryRun=False 关非豁免、留豁免
    rb1 = client.post('/api/tasks/bulk-close', json={'status': 'waiting'})
    db1 = rb1.get_json()
    assert db1['dryRun'] is True and db1['closedCount'] == 40 and len(db1['exempt']) == 5
    assert repo.get('t000')['status'] == 'waiting'

    rb2 = client.post('/api/tasks/bulk-close', json={'status': 'waiting', 'dryRun': False})
    db2 = rb2.get_json()
    assert db2['dryRun'] is False and db2['closedCount'] == 40 and len(db2['exempt']) == 5
    assert repo.get('t000')['status'] == 'closed'
    assert repo.get('ex00')['status'] == 'waiting'

    # 4) disk-usage 与 disk-hygiene（默认 dryRun=True；实跑永不删 plugins 与 bak）
    du = client.get('/api/tasks/disk-usage').get_json()
    assert 'dirs' in du and any(u['name'].endswith('.bak') for u in du.get('untouched') or [])
    # 5) /api/tasks/archive/run 默认 dryRun=True + /api/tasks/archive 可查
    ar1 = client.post('/api/tasks/archive/run', json={}).get_json()
    assert ar1['dryRun'] is True
    ar_list = client.get('/api/tasks/archive').get_json()
    assert 'tasks' in ar_list and 'total' in ar_list
    dh1 = client.post('/api/tasks/disk-hygiene', json={}).get_json()
    assert dh1['dryRun'] is True
    dh2 = client.post('/api/tasks/disk-hygiene', json={'dryRun': False}).get_json()
    assert dh2['dryRun'] is False
    assert (office / 'keep.bin').exists() and bak.exists()
    assert client.get('/api/system/disk-usage').status_code == 200


def test_cli_p1_commands_and_truncation_notice(monkeypatch, tmp_path, capsys):
    spec = importlib.util.spec_from_file_location(
        'deskport_cli_p1', os.path.join(os.path.dirname(__file__), '..', 'sdk', 'deskport_cli.py'))
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    cfg = {'default': 'hub', 'profiles': {
        'hub': {'url': 'http://hub:6789', 'token': 'tok-hub', 'node': 'local'}}}
    cpath = tmp_path / 'config.json'
    cpath.write_text(json.dumps(cfg))
    monkeypatch.setattr(cli, 'CONFIG', str(cpath))

    calls = []

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake(req, timeout=30):
        body = json.loads(req.data) if req.data else None
        calls.append((req.get_method(), req.full_url, body))
        if '/api/tasks?' in req.full_url or req.full_url.endswith('/api/tasks'):
            return Resp(json.dumps({
                'tasks': [{'id': 't1', 'status': 'waiting', 'waitingReason': 'delivered', 'node': 'xmu', 'title': 'demo'}],
                'total': 1298, 'returned': 1, 'offset': 0, 'truncated': True,
                'statusCounts': {'waiting': 100, 'closed': 1198},
                'truncationNotice': '仅返回 1/1298 条（offset=0），结果已截断',
            }).encode())
        return Resp(json.dumps({'ok': True, 'dryRun': True}).encode())

    monkeypatch.setattr(cli.urllib.request, 'urlopen', fake)

    # 1) task-list 带过滤分页 + 截断强提示
    cli.main(['task-list', '--limit', '20', '--offset', '40', '--status', 'waiting', '--waiting-reason', 'delivered'])
    out = capsys.readouterr().out
    assert 'waiting(delivered)' in out and '1298' in out and '截断' in out
    assert 'limit=20' in calls[-1][1] and 'offset=40' in calls[-1][1] and 'waitingReason=delivered' in calls[-1][1]

    # 2) task-bulk-close 默认 dryRun=True，--apply 才 dryRun=False
    cli.main(['task-bulk-close', '--status', 'waiting', '--older-than-days', '14'])
    assert calls[-1][0] == 'POST' and calls[-1][1].endswith('/api/tasks/bulk-close')
    assert calls[-1][2]['dryRun'] is True and calls[-1][2]['olderThanDays'] == 14.0
    cli.main(['task-bulk-close', '--ids', 't1', 't2', '--apply'])
    assert calls[-1][2]['dryRun'] is False and calls[-1][2]['ids'] == ['t1', 't2']

    # 3) task-archive / disk-usage / disk-hygiene
    cli.main(['task-archive', 'run'])
    assert calls[-1][1].endswith('/api/tasks/archive/run') and calls[-1][2]['dryRun'] is True
    cli.main(['disk-usage'])
    assert calls[-1][0] == 'GET' and calls[-1][1].endswith('/api/tasks/disk-usage')
    cli.main(['disk-hygiene'])
    assert calls[-1][0] == 'POST' and calls[-1][2]['dryRun'] is True
    cli.main(['disk-hygiene', '--apply'])
    assert calls[-1][2]['dryRun'] is False
