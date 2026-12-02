# -*- coding: utf-8 -*-
"""集成残留合并清理：只 abort 属于本工作项分支的 MERGE_HEAD。"""
import json

import pytest

import config as configMod
from modules import leads_inbox, state_owner, workitem_git, workitem_integrate
from modules import workitem_recover, workitem_state, workitem_store
from modules import workitem_core as core


def test_cleanup_stale_merge_without_merge_head(monkeypatch):
    monkeypatch.setattr(workitem_git, 'mergeHead', lambda repo: '')
    monkeypatch.setattr(workitem_git, 'mergeAbort',
                        lambda repo: pytest.fail('没有 MERGE_HEAD 不该 abort'))
    assert workitem_git.cleanupStaleMerge('/repo', 'wi/wi-1') == (True, '')


def test_cleanup_stale_merge_aborts_matching_branch(monkeypatch):
    monkeypatch.setattr(workitem_git, 'mergeHead', lambda repo: 'abc1234')
    monkeypatch.setattr(workitem_git, 'branchExists', lambda repo, branch: True)
    monkeypatch.setattr(workitem_git, 'isAncestor', lambda repo, a, b: True)
    calls = []
    monkeypatch.setattr(workitem_git, 'mergeAbort', lambda repo: calls.append(repo))
    ok, detail = workitem_git.cleanupStaleMerge('/repo', 'wi/wi-1')
    assert ok and '已自动清理' in detail
    assert calls == ['/repo']


def test_cleanup_stale_merge_rejects_foreign_merge(monkeypatch):
    monkeypatch.setattr(workitem_git, 'mergeHead', lambda repo: 'abc1234')
    monkeypatch.setattr(workitem_git, 'branchExists', lambda repo, branch: True)
    monkeypatch.setattr(workitem_git, 'isAncestor', lambda repo, a, b: False)
    monkeypatch.setattr(workitem_git, 'mergeAbort',
                        lambda repo: pytest.fail('外来合并绝不能 abort'))
    ok, detail = workitem_git.cleanupStaleMerge('/repo', 'wi/wi-1')
    assert not ok and '不属于工作项分支' in detail


def test_recover_cleans_integrating_workitem(tmp_path, monkeypatch):
    cfg = tmp_path / 'config.json'
    cfg.write_text(json.dumps({'password': 'pw'}), encoding='utf-8')
    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfg))
    monkeypatch.setattr(configMod, 'statePath',
                        lambda name: str(tmp_path / 'state' / name))
    monkeypatch.setattr(state_owner, 'ensureWritable', lambda *a, **k: None)
    repo = workitem_store.WorkitemRepository(str(tmp_path / 'state' / 'workitems.json'))
    monkeypatch.setattr(workitem_store, 'repo', repo)
    wi = repo.create({'id': 'wi-merge1', 'projectId': 'p1', 'title': 'merge',
                      'branch': 'wi/wi-merge1', 'worktree': '/wt/wi-merge1',
                      'implModel': 'm1', 'verifyModel': 'm2', 'footprint': ['*.py']})
    wi['state'] = workitem_state.INTEGRATING
    repo.save()
    monkeypatch.setattr(workitem_recover, '_adoptTasks', lambda wi: False)
    monkeypatch.setattr(core, '_project', lambda wi: {
        'repoPath': '/repo', 'node': 'remote'})
    calls = []
    monkeypatch.setattr(workitem_git, 'cleanupStaleMerge',
                        lambda repo, branch: calls.append((repo, branch)) or
                        (True, '已自动清理残留集成合并 abc1234'))
    monkeypatch.setattr(leads_inbox, 'emit', lambda *a, **k: None)
    result = workitem_recover.recover()
    assert result['judged'] == 1
    assert calls == [('/repo', 'wi/wi-merge1')]
    assert '已自动清理残留集成合并' in repo.get('wi-merge1')['judgmentReason']


def test_integrate_stops_when_stale_merge_is_foreign(monkeypatch):
    monkeypatch.setattr(workitem_store, 'appendLog', lambda *a, **k: '')
    monkeypatch.setattr(workitem_git, 'cleanupStaleMerge',
                        lambda repo, branch: (False, '外来合并'))
    monkeypatch.setattr(workitem_git, 'mergeNoCommit',
                        lambda *a: pytest.fail('未清理成功不该继续 merge'))
    done = []
    def record(*args):
        done.append(args)
    workitem_integrate._jobBody('wi-1', {'id': 'p1', 'repoPath': '/repo',
                                         'node': 'local'}, 'wi/wi-1', record)
    assert done and done[0][0] == 'wi-1' and done[0][1] == 'rework'
    assert done[0][2]['step'] == 'merge-cleanup'
