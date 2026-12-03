# -*- coding: utf-8 -*-
"""实施交付前暂存区闸门（反馈 e42169d5）。

HEAD 仍是旧基点、index/工作区却被刷成后续 main 内容时，git commit 会把
main 的改动以本分支提交形式夹带，污染审查 diff。平台验收前先查暂存区：
不干净 → needs_judgment，不盲目 merge main。
"""
import json
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import workitem_flow, workitem_git, workitem_projects
from modules import workitem_state, workitem_store
from modules import tasks_store as store
from modules.tasks_store import TaskRepository


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / 'config.json'
    cfg.write_text(json.dumps({'password': 'pw'}), encoding='utf-8')
    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfg))
    monkeypatch.setattr(configMod, 'statePath',
                        lambda name: str(tmp_path / 'state' / name))
    (tmp_path / 'state').mkdir()
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    monkeypatch.setattr(store, 'repo', TaskRepository(
        str(tmp_path / 'state' / 'tasks.json'),
        str(tmp_path / 'state' / 'logs')))
    monkeypatch.setattr(workitem_store, 'repo',
                        workitem_store.WorkitemRepository(
                            str(tmp_path / 'state' / 'workitems.json')))
    monkeypatch.setattr(workitem_projects, 'repo',
                        workitem_projects.ProjectRepository(
                            str(tmp_path / 'state' / 'projects.json')))
    return SimpleNamespace(tmp=tmp_path, monkeypatch=monkeypatch)


def _wi(env):
    from test_workitem_integrate import _realProject
    project = _realProject(env.tmp, 'echo gates', 'echo tests')
    wi = workitem_store.repo.create({
        'id': 'wi-d1rty1', 'projectId': project['id'], 'title': '暂存区守卫',
        'specText': 'x', 'branch': 'wi/wi-d1rty1',
        'worktree': str(env.tmp / 'wt' / 'wi-d1rty1'),
        'implModel': 'm1', 'verifyModel': 'm2', 'maxAttempts': 2,
        'footprint': ['*.py']})
    wi['state'] = workitem_state.IMPLEMENTING
    workitem_store.repo.save()
    return wi, project


def _stubGit(monkeypatch, dirty):
    monkeypatch.setattr(workitem_git, 'head', lambda p: 'abc1234')
    monkeypatch.setattr(workitem_git, 'mergeBase', lambda *a: 'base123')
    monkeypatch.setattr(workitem_git, 'diffFiles', lambda *a: [])
    monkeypatch.setattr(workitem_git, 'isAncestor', lambda *a: True)
    monkeypatch.setattr(workitem_git, 'indexDirty', lambda p: dirty)
    monkeypatch.setattr(workitem_git, 'dirtyFiles', lambda p: [])


def test_dirty_index_goes_to_judgment_without_merge(env, monkeypatch):
    wi, _project = _wi(env)
    _stubGit(env.monkeypatch, True)
    called = []
    env.monkeypatch.setattr(workitem_git, 'mergeMain',
                            lambda *a: called.append(1) or (True, ''))
    workitem_flow.processImplResult(
        wi, {'id': 't1', 'result': {'commit': 'abc1234', 'questions': []}})
    assert wi['state'] == workitem_state.NEEDS_JUDGMENT
    assert '已暂存改动' in (wi.get('judgmentReason') or '')
    assert not called, '暂存区不干净时不该盲目 merge main'


def test_clean_index_still_merges_main(env, monkeypatch):
    wi, _project = _wi(env)
    _stubGit(env.monkeypatch, False)
    called = []
    env.monkeypatch.setattr(workitem_git, 'mergeMain',
                            lambda *a: called.append(1) or (True, ''))
    env.monkeypatch.setattr(workitem_git, 'head', lambda p: 'synced1')
    verified = []
    from modules import workitem_setup
    env.monkeypatch.setattr(workitem_setup, '_ensureVerify',
                            lambda wi, project, target, base:
                            verified.append(target))
    workitem_flow.processImplResult(
        wi, {'id': 't1', 'result': {'commit': 'abc1234', 'questions': []}})
    assert called == [1]
    assert verified == ['synced1']
