# -*- coding: utf-8 -*-
"""工作项会话复用：显式来源、候选建议、fork 优先与失败回落。"""
import json
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import agent_nodes, events as eventsMod, state_owner, tasks_api, tasks_store as store
from modules import workitem_projects, workitem_sessions, workitem_setup, workitem_state
from modules import workitem_store, workitem_view
from test_workitem_engine import Stub, makeRepo

PASSWORD = 'pw-123456'
KIMI_ID = 'session_11111111-1111-1111-1111-111111111111'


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
    monkeypatch.setattr(agent_nodes, 'shutdownNodeSession', lambda node, sid: True)
    repo.load()
    stub = Stub(SimpleNamespace(tmp=tmp_path, repo=repo))
    monkeypatch.setattr(tasks_api, 'createTaskResponse', stub.create)
    monkeypatch.setattr(tasks_api, 'deliverMessage', stub.deliver)
    return SimpleNamespace(tmp=tmp_path, repo=repo, stub=stub,
                           monkeypatch=monkeypatch)


def _source(env, kind='impl', model='m1', effort='high', state='integrated',
            taskStatus='closed', lead='', wid='wi-a1b2c3', tid='a1b2c3d4e5f6'):
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    wi = workitem_store.repo.create({
        'id': wid, 'projectId': 'p1', 'lead': lead, 'title': '来源工作项',
        'state': state, 'implModel': model, 'verifyModel': 'm2',
        'implEffort': effort, 'verifyEffort': effort,
        'history': [{'at': time.time(), 'from': 'integrating',
                     'to': state, 'reason': 'test'}]})
    task = {
        'id': tid, 'title': '来源任务', 'status': taskStatus,
        'kimiSessionId': KIMI_ID, 'model': model, 'modelEffective': model,
        'effort': effort, 'expects': kind, 'workItemId': wid,
        'createdAt': time.time(), 'events': [], 'lastText': '',
    }
    env.repo.put(task)
    if kind == 'impl':
        wi['implTask'] = tid
    else:
        wi['verifyTasks'] = [tid]
    workitem_store.repo.save()
    return wi, task


def _target(sourceId, kind='impl', model='m1', effort='high'):
    return {'id': 'wi-d4e5f6', 'projectId': 'p1', 'lead': '',
            '%sSessionFrom' % kind: sourceId,
            '%sModel' % kind: model, '%sEffort' % kind: effort,
            'state': workitem_state.IMPLEMENTING, 'history': []}


def test_resolve_explicit_source_returns_fork(env):
    source, _task = _source(env)
    got = workitem_sessions.resolve(_target(source['id']), 'impl')
    assert got['mode'] == 'fork'
    assert got['workItemId'] == source['id']
    assert got['kimiSessionId'] == KIMI_ID


def test_resolve_rejects_active_and_incompatible_source(env):
    source, _task = _source(env, taskStatus='running')
    assert workitem_sessions.resolve(_target(source['id']), 'impl')['mode'] == 'new'
    source, _task = _source(env, model='other', wid='wi-b2c3d4', tid='b2c3d4e5f6a1')
    got = workitem_sessions.resolve(_target(source['id']), 'impl')
    assert got['mode'] == 'new'
    assert '模型' in got['reason']


def test_suggest_only_integrated_compatible_sources(env):
    good, _task = _source(env)
    other = workitem_store.repo.create({
        'id': 'wi-b2c3d4', 'projectId': 'p1', 'title': '未集成',
        'state': workitem_state.IMPLEMENTING, 'implModel': 'm1',
        'implEffort': 'high', 'history': []})
    got = workitem_sessions.suggest('p1', 'impl', model='m1', effort='high')
    assert [x['workItemId'] for x in got] == [good['id']]
    assert got[0]['mode'] == 'fork'
    assert other['id'] not in [x['workItemId'] for x in got]


def test_create_uses_fork_and_records_source(env):
    source, _task = _source(env)
    payload, code = workitem_setup.create({
        'projectId': 'p1', 'title': '链式下一项', 'specText': '做下一项',
        'implModel': 'm1', 'verifyModel': 'm2',
        'implEffort': 'high', 'verifyEffort': 'high',
        'implSessionFrom': source['id'], 'footprint': ['*.py']})
    assert code == 201, payload
    wi = workitem_store.repo.get(payload['workItem']['id'])
    assert env.stub.created[0]['kimiSessionId'] == KIMI_ID
    assert env.stub.created[0]['fork'] is True
    assert wi['implSessionSource']['mode'] == 'fork'
    assert wi['implSessionSource']['workItemId'] == source['id']
    assert any(h.get('event') == 'session_reuse' for h in wi['history'])
    assert workitem_view.brief(wi)['implSessionSource']['mode'] == 'fork'


def test_create_falls_back_to_new_session(env, monkeypatch):
    source, _task = _source(env)
    original = env.stub.create
    calls = []

    def create(data, start=True):
        calls.append(dict(data))
        if data.get('kimiSessionId'):
            return {'error': '会话占用'}, 409
        return original(data, start)

    monkeypatch.setattr(tasks_api, 'createTaskResponse', create)
    payload, code = workitem_setup.create({
        'projectId': 'p1', 'title': '回落新会话', 'specText': 'x',
        'implModel': 'm1', 'verifyModel': 'm2',
        'implEffort': 'high', 'verifyEffort': 'high',
        'implSessionFrom': source['id'], 'footprint': ['*.py']})
    assert code == 201, payload
    assert len(calls) == 2
    assert calls[0].get('kimiSessionId') == KIMI_ID
    assert not calls[1].get('kimiSessionId')
    wi = workitem_store.repo.get(payload['workItem']['id'])
    assert wi['implSessionSource']['mode'] == 'new'
    assert '复用失败' in wi['implSessionSource']['reason']


def test_validate_create_checks_session_source_ids():
    clean, errors = workitem_state.validateCreate({
        'specText': 'x', 'implModel': 'm1', 'verifyModel': 'm2',
        'implSessionFrom': 'bad', 'verifySessionFrom': 'wi-a1b2c3',
        'footprint': ['a.py']})
    assert 'implSessionFrom' in errors
    assert clean['verifySessionFrom'] == 'wi-a1b2c3'
