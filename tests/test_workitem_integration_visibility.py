# -*- coding: utf-8 -*-
"""集成失败可见性：状态/摘要落库与日志读取接口。"""
import json

import pytest
from types import SimpleNamespace

import config as configMod
from modules import events as eventsMod, state_owner, tasks_store as store
from modules import workitem_pipeline, workitem_projects, workitem_state, workitem_store

PASSWORD = 'pw-123456'


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfgfile = tmp_path / 'config.json'
    cfgfile.write_text(json.dumps({'password': PASSWORD}), encoding='utf-8')

    def statePath(name):
        return str(tmp_path / 'state' / name)

    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfgfile))
    monkeypatch.setattr(configMod, 'statePath', statePath)
    configMod._cache.update(mtime=None, data=None)
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: {})
    monkeypatch.setattr(state_owner, '_mode', '')
    monkeypatch.setattr(state_owner, '_ownerPid', 0)
    monkeypatch.setattr(state_owner, 'ensureWritable', lambda *a, **k: None)
    repo = store.TaskRepository(statePath('tasks.json'), statePath('logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'taskroot'))
    monkeypatch.setattr(workitem_store, 'repo',
                        workitem_store.WorkitemRepository(statePath('workitems.json')))
    monkeypatch.setattr(workitem_projects, 'repo',
                        workitem_projects.ProjectRepository(statePath('projects.json')))
    monkeypatch.setattr(workitem_pipeline.workitem_actions, 'sendToImpl',
                        lambda *a, **k: True)
    repo.load()
    return SimpleNamespace(tmp=tmp_path, repo=repo, monkeypatch=monkeypatch)


def _integrating(env):
    wi = workitem_store.repo.create({
        'id': 'wi-a1b2c3', 'projectId': 'p1', 'title': '集成可见性',
        'state': workitem_state.INTEGRATING, 'attempt': 1,
        'maxAttempts': 3, 'history': []})
    return wi


def test_gate_failure_records_status_and_summary(env):
    wi = _integrating(env)
    out = '== 8. UI 契约 ==\n  ✓ 页面\n失败项：\n  - 核心 test_all\n----- gates: fail'
    workitem_pipeline.integrationDone(
        wi['id'], 'rework', {'step': 'gates', 'out': out})
    got = workitem_store.repo.get(wi['id'])['integration']
    assert got['gates'] == 'fail'
    assert got['tests'] == 'not-run'
    assert got['failureStep'] == 'gates'
    assert '失败项' in got['failureSummary']
    assert '核心 test_all' in got['failureSummary']


def test_test_failure_records_gate_pass_and_test_fail(env):
    wi = _integrating(env)
    workitem_pipeline.integrationDone(
        wi['id'], 'rework', {'step': 'tests', 'out': 'FAILED test_a.py::test_x'})
    got = workitem_store.repo.get(wi['id'])['integration']
    assert got['gates'] == 'pass'
    assert got['tests'] == 'fail'
    assert 'test_a.py::test_x' in got['failureSummary']


def test_integration_log_endpoint_returns_remote_log_text(env, monkeypatch):
    from app import create_app
    wi = _integrating(env)
    workitem_store.appendLog(wi['id'], '失败项：\n  - 核心 test_all\n')
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(env.tmp / 'nav'))
    client = app.test_client()
    assert client.post('/login', data={'password': PASSWORD}).status_code == 302
    resp = client.get('/api/workitems/%s/integration-log' % wi['id'])
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert '核心 test_all' in body['log']
    assert body['logTail'] == body['log'][-8000:]
