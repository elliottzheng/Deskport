# -*- coding: utf-8 -*-
"""审批身份精确匹配（反馈 c4899f3e）：续接后 requestId 重编号，
approve 可带事件 seq 或 permKey 点名；旧 requestId-only 调用兼容。"""
import hashlib
import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import tasks_api
from modules import tasks_store as store
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'p' * 24
H = {'X-Agent-Token': TOKEN}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens', lambda: [
        {'id': 't1', 'name': '测试智能体',
         'tokenHash': hashlib.sha256(TOKEN.encode()).hexdigest()}])
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    monkeypatch.setattr(tasks_api.runner, '_startTask', lambda t, m: None)
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(nodesMod, '_healthModels',
                        {'at': time.monotonic(), 'data': {}})
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), repo=repo)


def _pending(env, requestId='13', seq=123, permKey='13#123'):
    tid = env.client.post('/api/tasks', headers=H,
                          data=json.dumps({'prompt': 'x'}),
                          content_type='application/json').get_json()['task']['id']
    with env.repo.lock:
        env.repo.setAgent(tid, {
            'perm': {'requestId': requestId, 'seq': seq, 'permKey': permKey,
                     'callId': 'c1', 'title': 'Bash', 'args': {'command': 'x'},
                     'options': [{'optionId': 'o1', 'name': '允许',
                                  'kind': 'allow_once'}]},
            'permDecision': {'value': None}, 'permEvent': threading.Event(),
            'queue': queue.Queue()})
    return tid


def _approve(env, tid, **extra):
    body = {'requestId': '13', 'optionId': 'o1'}
    body.update(extra)
    return env.client.post('/api/tasks/%s/permission' % tid, headers=H,
                           data=json.dumps(body),
                           content_type='application/json')


def test_permission_approve_accepts_exact_seq(env):
    tid = _pending(env)
    assert _approve(env, tid, seq=123).status_code == 200
    assert _approve(env, tid, seq=999).status_code == 409


def test_permission_approve_accepts_perm_key(env):
    tid = _pending(env)
    assert _approve(env, tid, permKey='13#123').status_code == 200
    assert _approve(env, tid, permKey='13#999').status_code == 409


def test_permission_approve_legacy_request_id_still_works(env):
    tid = _pending(env)
    assert _approve(env, tid).status_code == 200
