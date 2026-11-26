# -*- coding: utf-8 -*-
"""M5 内存水位准入（反馈 0f41efed）：可用内存 < 2GB 时新 auto/yolo 任务
不放行（429 带「等待内存」与当前水位，退避重试即恢复）；并发上限 429 的
payload 构造下沉到 task_admission 后语义不变。
"""
import hashlib
import json
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import task_admission
from modules import tasks_store as store
from modules import tasks_api
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'm' * 24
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


def _lowMemory(monkeypatch, mb=500):
    monkeypatch.setattr(task_admission, 'availableMB', lambda: mb)


def _running(env, node='local', **extra):
    task = {'id': 't-run-' + node, 'title': '占位', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'running', 'node': node,
            'workspace': str(env.tmp / 'root')}
    task.update(extra)
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    return task


def create(env, body):
    return env.client.post('/api/tasks', headers=H, data=json.dumps(body),
                           content_type='application/json')


# ---------------------------------------------------------------- 单元

def test_memory_error_only_gates_unattended_modes(monkeypatch):
    _lowMemory(monkeypatch)
    assert task_admission.memoryError('local', 'auto')['waitingMemory'] is True
    assert task_admission.memoryError('local', 'yolo')['waitingMemory'] is True
    assert task_admission.memoryError('local', 'default') is None, '有人在看不拦'
    assert task_admission.memoryError('local', 'plan') is None


def test_memory_error_payload_shape(monkeypatch):
    _lowMemory(monkeypatch, 1024)
    err = task_admission.memoryError('local', 'auto')
    assert err['memoryMB'] == 1024
    assert err['memoryFloorMB'] == task_admission.MEMORY_FLOOR_MB
    assert '排队等待' in err['error'] and '内存' in err['error']


def test_unknown_memory_reading_does_not_block(monkeypatch):
    """取不到水位（None）时放行——探测失败不该挡住正常派活。"""
    monkeypatch.setattr(task_admission, 'availableMB', lambda: None)
    assert task_admission.memoryError('local', 'auto') is None


def test_admission_memory_gate_precedes_concurrency(monkeypatch):
    _lowMemory(monkeypatch)
    gate = task_admission.admission('local', 1, [{'id': 'x'}], mode='auto')
    assert gate and gate['waitingMemory'] is True


def test_admission_concurrency_payload_preserved(monkeypatch):
    """并发上限 429 的形状（error/node/limit/running/holders）原样保留。"""
    monkeypatch.setattr(task_admission, 'availableMB', lambda: 8192)
    holders = [{'id': 't-run-local', 'owner': '测试智能体', 'title': '占位'}]
    gate = task_admission.admission('local', 1, holders, mode='auto')
    assert gate['error'].startswith('执行点 local 并发任务已达上限 1')
    assert gate['limit'] == 1 and gate['running'] == 1
    assert gate['holders'][0]['id'] == 't-run-local'


def test_gate_start_emits_waiting_memory_event(env, monkeypatch):
    """启动准入（_startTask 共用）：内存不足不启动 + 任务卡留痕。"""
    _lowMemory(monkeypatch)
    task = {'id': 't-gate', 'title': 'x', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'queued', 'node': 'local', 'mode': 'auto',
            'workspace': str(env.tmp / 'root')}
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    err = task_admission.gateStart(task)
    assert err and err['waitingMemory'] is True
    assert any('等待内存' in (e.get('text') or '')
               for e in task['events'] if e.get('type') == 'status')


# ---------------------------------------------------------------- 端到端

def test_create_auto_task_blocked_by_low_memory(env, monkeypatch):
    """POST /api/tasks mode=auto + 低内存 → 429 waitingMemory，不建卡。"""
    _lowMemory(monkeypatch)
    r = create(env, {'prompt': '跑批数据', 'mode': 'auto'})
    assert r.status_code == 429, r.get_json()
    body = r.get_json()
    assert body['waitingMemory'] is True and body['memoryMB'] == 500
    assert env.repo.list() == [], '不建卡就不占名额'


def test_create_default_task_not_blocked(env, monkeypatch):
    _lowMemory(monkeypatch)
    r = create(env, {'prompt': '跑批数据', 'mode': 'default'})
    assert r.status_code == 202, r.get_json()


def test_create_task_passes_when_memory_recovers(env, monkeypatch):
    _lowMemory(monkeypatch, 500)
    r = create(env, {'prompt': '跑批数据', 'mode': 'auto'})
    assert r.status_code == 429
    monkeypatch.setattr(task_admission, 'availableMB', lambda: 8192)
    r2 = create(env, {'prompt': '再跑批', 'mode': 'auto'})
    assert r2.status_code == 202, '水位恢复自动放行'
