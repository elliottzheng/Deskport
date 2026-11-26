# -*- coding: utf-8 -*-
"""M3 轮中 steering opt-in（反馈 ece9ba87）：POST /message 带 steer=true 时
请求不打断地注入当前轮。

ACP 现行子集没有轮中注入通道（prompt 以回合为界），三种执行端客户端都不暴露
steer()——如实 409 + 说明，不许假成功；客户端暴露 steer(text) 即自动接入
（本文件用桩客户端验证注入路径）。steer 缺省 false 行为完全不变；会话未在
运行时 steer=true 照常立即投递。
"""
import hashlib
import json
import queue
import threading
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import tasks_store as store
from modules import tasks_api
from modules import tasks_runner as runner
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 's' * 24
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
H = {'X-Agent-Token': TOKEN}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens',
                        lambda: [{'id': 't1', 'name': '测试智能体',
                                  'tokenHash': TOKEN_HASH}])
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    monkeypatch.setattr(tasks_api.runner, '_startTask', lambda t, m: None)
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(nodesMod, '_healthModels',
                        {'at': 0.0, 'data': {}})
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), repo=repo, tmp=tmp_path)


def _newTask(env, status='running', **extra):
    task = {'id': 't-steer', 'title': '插话', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': status, 'sessionId': 'sess-1',
            'workspace': str(env.tmp / 'root'), 'node': 'local'}
    task.update(extra)
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    return task


class PlainClient:
    """现行执行端：没有 steer 能力（KimiAcp/Remote/Federation 同款）。"""

    def cancel(self):
        pass


class SteerableClient(PlainClient):
    """将来支持轮中注入的执行端：暴露 steer(text)。"""

    def __init__(self):
        self.steered = []

    def steer(self, text):
        self.steered.append(text)


def msg(env, tid, body):
    return env.client.post('/api/tasks/%s/message' % tid, headers=H,
                           data=json.dumps(body),
                           content_type='application/json')


def test_steer_unsupported_returns_409_honestly(env):
    """running + 执行端不支持 → 409 如实说明，不假成功、不静默排队。"""
    task = _newTask(env)
    env.repo.setAgent(task['id'], {'queue': queue.Queue(),
                                   'client': PlainClient()})
    r = msg(env, task['id'], {'text': '先看下进度', 'steer': True})
    assert r.status_code == 409, r.get_json()
    body = r.get_json()
    assert body['steerSupported'] is False
    assert '不支持轮中插话' in body['error']
    assert not task.get('messageQueue'), '不许静默入队'


def test_steer_supported_injects_without_queue(env):
    """执行端支持 steer() → 立即注入：不排队、不打断，事件流留痕。"""
    task = _newTask(env)
    client = SteerableClient()
    env.repo.setAgent(task['id'], {'queue': queue.Queue(),
                                   'client': client})
    r = msg(env, task['id'], {'text': '顺便看下内存', 'steer': True})
    assert r.status_code == 202, r.get_json()
    assert r.get_json()['steered'] is True
    assert client.steered == ['顺便看下内存']
    assert not task.get('messageQueue')
    userEvents = [e for e in task['events'] if e.get('type') == 'user']
    assert userEvents and userEvents[-1].get('steer') is True
    assert any('已注入当前轮' in (e.get('text') or '')
               for e in task['events'] if e.get('type') == 'status')


def test_steer_on_waiting_session_delivers_normally(env):
    """会话未在运行：steer=true 无效果，消息照常立即投递（唤醒队列）。"""
    task = _newTask(env, status='waiting')
    agent = {'queue': queue.Queue(), 'client': PlainClient()}
    env.repo.setAgent(task['id'], agent)
    r = msg(env, task['id'], {'text': '继续干活', 'steer': True})
    assert r.status_code == 202, r.get_json()
    assert r.get_json().get('ok') is True
    assert task.get('status') == 'running'
    item = agent['queue'].get(timeout=2)
    assert item['type'] == 'message' and item['text'] == '继续干活'


def test_default_without_steer_unchanged(env):
    """缺省 steer=false：running 中发消息照旧入队等轮末（R5-5 语义不变）。"""
    task = _newTask(env)
    env.repo.setAgent(task['id'], {'queue': queue.Queue(),
                                   'client': PlainClient()})
    r = msg(env, task['id'], {'text': '排队消息'})
    assert r.status_code == 202
    body = r.get_json()
    assert body['queued'] is True and body['position'] == 1
    assert len(task['messageQueue']) == 1
