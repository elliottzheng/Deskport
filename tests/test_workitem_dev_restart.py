# -*- coding: utf-8 -*-
"""集成门禁前后 DEV 重启钩子。"""
import json
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod, state_owner, tasks_store as store
from modules import workitem_git, workitem_integrate, workitem_projects
from modules import workitem_state, workitem_store


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / 'config.json'
    cfg.write_text(json.dumps({'password': 'pw'}), encoding='utf-8')
    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfg))
    monkeypatch.setattr(configMod, 'statePath',
                        lambda name: str(tmp_path / 'state' / name))
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    monkeypatch.setattr(state_owner, '_mode', '')
    monkeypatch.setattr(state_owner, '_ownerPid', 0)
    monkeypatch.setattr(state_owner, 'ensureWritable', lambda *a, **k: None)
    repo = store.TaskRepository(str(tmp_path / 'state' / 'tasks.json'),
                                str(tmp_path / 'state' / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(workitem_store, 'repo',
                        workitem_store.WorkitemRepository(
                            str(tmp_path / 'state' / 'workitems.json')))
    monkeypatch.setattr(workitem_projects, 'repo',
                        workitem_projects.ProjectRepository(
                            str(tmp_path / 'state' / 'projects.json')))
    project = workitem_projects.repo.put({
        'id': 'p1', 'name': 'p1', 'repoPath': str(tmp_path / 'repo'),
        'worktreeRoot': str(tmp_path / 'wt'), 'mainBranch': 'main',
        'gatesCmd': 'gates', 'testCmd': 'tests',
        'devRestartCmd': 'restart-dev', 'devRestartTimeoutSec': 900})
    wi = workitem_store.repo.create({
        'id': 'wi-a1b2c3', 'projectId': 'p1', 'title': 'dev restart',
        'state': workitem_state.INTEGRATING, 'attempt': 1,
        'maxAttempts': 3, 'history': []})
    return SimpleNamespace(project=project, wi=wi, monkeypatch=monkeypatch)


def _gitStubs(env, calls):
    env.monkeypatch.setattr(workitem_git, 'cleanupStaleMerge',
                            lambda repo, branch: (True, ''))
    env.monkeypatch.setattr(workitem_git, 'mergeNoCommit',
                            lambda repo, branch: (True, ''))
    env.monkeypatch.setattr(workitem_git, 'mergeAbort',
                            lambda repo: calls.append('abort'))
    env.monkeypatch.setattr(workitem_git, 'commitMerge',
                            lambda repo, msg: 'abc1234')


def test_gate_failure_restarts_dev_before_and_after_abort(env):
    calls = []
    timeouts = []
    _gitStubs(env, calls)

    def step(wid, name, cmd, cwd, timeout, tmp, project=None):
        calls.append(name)
        timeouts.append((name, timeout))
        return ('fail', 'bad gate') if name == 'gates' else ('ok', '')

    env.monkeypatch.setattr(workitem_integrate, '_step', step)
    done = []
    workitem_integrate._jobBody(env.wi['id'], env.project, 'wi/x',
                                lambda *a: done.append(a))
    assert calls == ['dev-restart', 'gates', 'abort', 'dev-restart']
    assert [t for n, t in timeouts if n == 'dev-restart'] == [900, 900]
    assert done and done[0][1] == 'rework'


def test_success_restarts_dev_once_before_gates(env):
    calls = []
    _gitStubs(env, calls)
    env.monkeypatch.setattr(workitem_integrate, '_step',
                            lambda wid, name, *a, **k:
                            calls.append(name) or ('ok', ''))
    done = []
    workitem_integrate._jobBody(env.wi['id'], env.project, 'wi/x',
                                lambda *a: done.append(a))
    assert calls == ['dev-restart', 'gates', 'tests']
    assert done and done[0][1] == 'ok'
