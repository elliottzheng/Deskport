# -*- coding: utf-8 -*-
"""M4 轮末 detached 子进程兜底（反馈 37f11d22）：执行方把活丢进后台就收工
——收工放行（一期不强杀），但必须可见：事件流警告 + 任务卡「后台进程 N 个
在跑」。两个检测源：工具调用参数的后台形状（run_in_background / 裸 & / nohup
/ start /b）与本机执行端子树/孤儿进程扫描（psutil）。
"""
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import task_bg_procs
from modules import tasks_store as store
from modules import tasks_api
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'b' * 24
TOKEN_HASH = __import__('hashlib').sha256(TOKEN.encode()).hexdigest()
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


class FakeClient:
    def __init__(self, pid=0):
        self.pid = pid


def _task(env, seq0=0):
    task = {'id': 't-bg', 'title': '后台', 'prompt': 'p', 'seq': seq0,
            'events': [], 'status': 'running',
            'workspace': str(env.tmp / 'root'), 'node': 'local'}
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    return task


def _toolEvent(env, task, name, args):
    return store.repo.append_event(task, 'tool', name=name, args=args,
                                   callId='c-' + name)


def test_background_shaped_tool_call_warns(env):
    """run_in_background 调用 → 轮末警告 + 任务卡计数。"""
    task = _task(env)
    _toolEvent(env, task, 'Bash', '{"command": "python dl.py", '
                                  '"run_in_background": true}')
    task_bg_procs.warnSurvivors(task, FakeClient(), 0)
    assert task['backgroundProcs']['count'] == 1
    assert any('后台进程' in (e.get('text') or '')
               for e in task['events'] if e.get('type') == 'status')
    detail = env.client.get('/api/tasks/%s' % task['id'],
                            headers=H).get_json()['task']
    assert detail['backgroundProcs']['count'] == 1


def test_bare_ampersand_command_warns(env):
    """裸 & 后台分隔（`python x.py &`）同样命中。"""
    task = _task(env)
    _toolEvent(env, task, 'Bash', '{"command": "python dl.py &"}')
    task_bg_procs.warnSurvivors(task, FakeClient(), 0)
    assert task['backgroundProcs']['count'] == 1


def test_clean_turn_no_warning_and_clears(env):
    """干净轮次不报警；曾报过的在清空后落一条「后台进程已清空」。"""
    task = _task(env)
    task['backgroundProcs'] = {'count': 1, 'at': 1.0, 'pids': []}
    task_bg_procs.warnSurvivors(task, FakeClient(), 0)
    assert task['backgroundProcs'] is None
    assert any('后台进程已清空' in (e.get('text') or '')
               for e in task['events'] if e.get('type') == 'status')


def test_background_count_filters_dead_pids(env):
    """任务卡读取时过滤已死进程：死掉的不虚占计数。"""
    task = _task(env)
    task['backgroundProcs'] = {'count': 3, 'at': 1.0,
                               'pids': [os.getpid(), 999999999]}
    live = task_bg_procs.backgroundProcs(task)
    assert live['count'] == 2, '活着的自己 + 1 个形状调用；死 pid 不计'
    task['backgroundProcs'] = {'count': 1, 'at': 1.0, 'pids': [999999999]}
    assert task_bg_procs.backgroundProcs(task) is None


def test_live_detached_child_detected_by_process_scan(env):
    """进程扫描：轮初基线后 spawn 的活子进程（挂在本进程子树下）算后台。"""
    task = _task(env)
    client = FakeClient(pid=os.getpid())     # 假装执行端就是本进程
    task_bg_procs.markBaseline(task, client)
    child = subprocess.Popen(
        [sys.executable, '-c', 'import time; time.sleep(30)'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        task_bg_procs.warnSurvivors(task, client, 0)
        assert task['backgroundProcs'] is not None
        assert child.pid in (task['backgroundProcs'].get('pids') or [])
        assert any('后台进程' in (e.get('text') or '')
                   for e in task['events'] if e.get('type') == 'status')
    finally:
        child.kill()
        child.wait(timeout=10)


def test_transient_child_exiting_before_turn_end_not_counted(env, monkeypatch):
    """轮内退出快的子进程不算后台（轮末已不在）。"""
    # 并行套件会启停大量短进程，全机快照可能遇到 PID 复用；本用例只验证
    # “轮末快照无新进程”的判定，固定快照避免无关进程误报。
    snapshot = task_bg_procs._snapshot()
    monkeypatch.setattr(task_bg_procs, '_snapshot', lambda: dict(snapshot))
    task = _task(env)
    client = FakeClient(pid=os.getpid())
    task_bg_procs.markBaseline(task, client)
    child = subprocess.Popen(
        [sys.executable, '-c', 'import time; time.sleep(0.2)'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child.wait(timeout=10)
    task_bg_procs.warnSurvivors(task, client, 0)
    assert task.get('backgroundProcs') is None
