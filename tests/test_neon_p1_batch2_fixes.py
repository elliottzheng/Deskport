# -*- coding: utf-8 -*-
"""Neon Batch 2 Fix（Muse 审阅阻断项与重要项）回归测试。"""
from test_neon_p1_batch2 import _isolate, _mkTask


def test_bulk_close_protects_running_queued_and_rejects_empty_filter(monkeypatch, tmp_path):
    import auth
    import pytest
    from app import create_app
    from modules import task_archive

    _state_dir, repo, _audits, _inbox = _isolate(monkeypatch, tmp_path)
    now = 1_800_000_000.0
    repo.put(_mkTask('run-1', 'running', age_days=20.0, now=now))
    repo.put(_mkTask('q-1', 'queued', age_days=20.0, now=now))
    repo.put(_mkTask('wait-1', 'waiting', age_days=20.0, now=now))
    repo.save()

    # 1) 无任何筛选条件直接拒绝（函数层 ValueError）
    with pytest.raises(ValueError):
        task_archive.bulkClose(dry_run=True)

    # 2) HTTP 层无筛选条件返回 400
    nav = tmp_path / 'nav-bc'
    nav.mkdir()
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(nav))
    monkeypatch.setattr(auth, 'isAuthenticated', lambda: True)
    client = app.test_client()
    r400 = client.post('/api/tasks/bulk-close', json={'dryRun': False})
    assert r400.status_code == 400

    # 3) 即使显式传 ids 且 force=True，running/queued 一律跳过不关
    res = task_archive.bulkClose(ids=['run-1', 'q-1', 'wait-1'], dry_run=False, force=True, now=now)
    assert res['closedCount'] == 1
    assert [x['id'] for x in res['closed']] == ['wait-1']
    skipped_map = {x['id']: x['reason'] for x in res['skipped']}
    assert skipped_map == {'run-1': 'active_status_not_allowed', 'q-1': 'active_status_not_allowed'}
    assert repo.get('run-1')['status'] == 'running'
    assert repo.get('q-1')['status'] == 'queued'
    assert repo.get('wait-1')['status'] == 'closed'


def test_auto_archive_default_disabled_and_notice_reset_on_activity(monkeypatch, tmp_path):
    from modules import task_archive

    _state_dir, repo, _audits, inbox = _isolate(monkeypatch, tmp_path)
    now = 1_800_000_000.0

    # 1) 默认关闭：enabled() 为 False，tick() 不执行自动关闭
    assert task_archive.enabled() is False
    repo.put(_mkTask('idle-old', 'waiting', age_days=20.0, now=now))
    repo.save()
    monkeypatch.setattr(task_archive, '_bootAt', now - 1000)
    monkeypatch.setattr(task_archive, '_lastSweepAt', 0.0)
    assert task_archive.tick(now=now) is None
    assert repo.get('idle-old')['status'] == 'waiting'

    # 2) 预告标记清零：发出预告后任务有新活动（lastActiveAt > autoArchiveWarnedAt），
    #    不得带着旧预告直接关闭，必须清零重新计时
    t = _mkTask('deliv-active', 'waiting', age_days=8.0, now=now, resultCount=1)
    repo.put(t)
    repo.save()
    r1 = task_archive.autoArchiveSweep(now=now, dry_run=False)
    assert [x['id'] for x in r1['warned']] == ['deliv-active']
    assert repo.get('deliv-active')['autoArchiveWarnedAt'] == now

    # 模拟 2 小时后任务续聊活动，随后再过 8 天（idle=8d >= 7d）再次巡检
    active_at = now + 7200
    repo.get('deliv-active')['lastActiveAt'] = active_at
    repo.save()
    later = active_at + 8.0 * 86400.0
    r2 = task_archive.autoArchiveSweep(now=later, dry_run=False)
    # 旧预告应被清零并重新发预告，不得直接关闭
    assert repo.get('deliv-active')['status'] == 'waiting'
    assert [x['id'] for x in r2['warned']] == ['deliv-active']
    assert repo.get('deliv-active')['autoArchiveWarnedAt'] == later
    assert len(inbox) == 2


def test_exemptions_fail_closed_and_status_counts_full_scope(monkeypatch, tmp_path):
    import auth
    from app import create_app
    from modules import task_archive

    _state_dir, repo, _audits, _inbox = _isolate(monkeypatch, tmp_path)
    now = 1_800_000_000.0
    # 1) 豁免 fail-closed：workitem 查询失败返回 None 时，带 workItemId 的任务必须豁免不关
    monkeypatch.setattr(task_archive, '_activeWorkitemIds', lambda: None)
    repo.put(_mkTask('wi-task', 'waiting', age_days=20.0, now=now, workItemId='wi-err01'))
    repo.save()
    r_wi = task_archive.autoArchiveSweep(now=now, dry_run=False)
    assert repo.get('wi-task')['status'] == 'waiting'
    assert any(x['id'] == 'wi-task' and 'exemption_check_failed' in x['reason'] for x in r_wi['exempt'])

    # runningClient 抛异常时同样 fail-closed
    monkeypatch.setattr(repo, 'runningClient', lambda _tid: (_ for _ in ()).throw(RuntimeError('boom')))
    assert task_archive.exemptionReason(repo.get('wi-task')) == 'exemption_check_failed'

    # 2) statusCounts 全量口径：跨分页一致且之和等于 total
    for i in range(25):
        repo.put(_mkTask('pg%02d' % i, 'waiting' if i < 15 else 'closed', age_days=1.0, now=now))
    repo.save()
    nav = tmp_path / 'nav-pg'
    nav.mkdir()
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(nav))
    monkeypatch.setattr(auth, 'isAuthenticated', lambda: True)
    client = app.test_client()
    p1 = client.get('/api/tasks?limit=10&offset=0').get_json()
    p2 = client.get('/api/tasks?limit=10&offset=10').get_json()
    assert p1['returned'] == 10 and p2['returned'] == 10
    assert p1['total'] == p2['total'] == 26
    assert p1['statusCounts'] == p2['statusCounts']
    assert sum(p1['statusCounts'].values()) == p1['total']


def test_p1_chinese_utf8_no_mojibake():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    for rel in ('modules/task_state.py', 'modules/task_archive.py',
                'modules/task_archive_api.py', 'docs/agent-api.md',
                'docs/agent-kit.md', '.agents/skills/deskport/SKILL.md'):
        text = (root / rel).read_text(encoding='utf-8')
        cjk = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff')
        assert cjk > 50, '%s 缺少正常中文内容' % rel
        assert '??' not in text, '%s 出现中文编码损坏 ??' % rel
        assert '\ufffd' not in text, '%s 出现替换符 U+FFFD' % rel
