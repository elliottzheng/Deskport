# -*- coding: utf-8 -*-
"""R5-4（方向反转）：/api/tasks/nodes 默认不带探测字段（?modelStatus=1 才带、
只列已探测）、probe 响应瘦身 {node, queued, models, timeoutSec}、自动探测默认关闭
（modelProbe=false → node 启动零 kimi -p；web nudge 不发起）。"""
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import config as configMod
from test_workitem_api import env as workitemEnv, call as workitemCall
from test_workitem_api import login as workitemLogin, makeRepo

TOKEN = 'tok-' + 'm' * 24          # 与 test_model_probe.py 的 H/TOKEN 同款
H = {'X-Agent-Token': TOKEN}
NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        'agent_node')
# ---------------------------------------------------------------- web 侧

class _NullProber:
    """web 测试替身：stdio 探测托管（绝不碰真 kimi 与真实数据目录）。"""
    def status(self, declared=()):
        return {m: {'usable': None, 'checkedAt': 0, 'error': ''}
                for m in (declared or [])}
    def usableModels(self, declared=()):
        return []


@pytest.fixture
def webEnv(tmp_path, monkeypatch):
    import hashlib
    import modules.agent_nodes as nodesMod
    import modules.model_availability as availMod
    from modules import events as eventsMod
    from modules import tasks_api
    from modules import tasks_store as store
    from modules.tasks_store import TaskRepository
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    monkeypatch.setattr(configMod, 'getAgentTokens',
                        lambda: [{'id': 't1', 'name': '测试智能体',
                                  'tokenHash': hashlib.sha256(
                                      TOKEN.encode()).hexdigest()}])
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    monkeypatch.setattr(tasks_api.runner, '_startTask', lambda t, m: None)
    nodes = [{'name': 'ai-xmyz', 'url': 'http://127.0.0.1:1', 'token': '',
              'via': 'x', 'remote': '',
              'models': ['bad/m1', 'good/m2', 'idle/m3'], 'model': 'good/m2'}]
    monkeypatch.setattr(configMod, 'getAgentNodes', lambda: nodes)
    monkeypatch.setattr(configMod, 'getLocalAgentNode', lambda: None)
    monkeypatch.setattr(configMod, 'getRemotes', lambda: [])
    # 新鲜缓存：不触发后台刷新线程，杜绝真实网络；MS=已探测结果桩。
    # 桩函数而不是 _healthModels 字典：别的测试用过期默认缓存触发的后台
    # 刷新线程能活两分钟、每轮往模块全局写真实探测结果，只桩字典的话桩会
    # 被它打脏（并行负载下实测 /api/tasks/nodes?modelStatus=1 的
    # modelStatus 被写空 → KeyError）。
    MS = {'bad/m1': {'usable': False, 'checkedAt': int(time.time() * 1000),
                     'reason': 'timeout', 'timeoutSec': 30, 'retryAfterSec': 60,
                     'error': '探测超时(30s)'},
          'good/m2': {'usable': True, 'checkedAt': 1, 'reason': 'ok', 'error': ''}}
    _CACHE = {'ai-xmyz': {'models': ['bad/m1', 'good/m2', 'idle/m3'],
                          'default': 'good/m2', 'modelStatus': MS,
                          'usableModels': ['good/m2']}}
    monkeypatch.setattr(nodesMod, '_healthModelsCached',
                        lambda maxAgeSec=60: {k: dict(v)
                                              for k, v in _CACHE.items()})
    monkeypatch.setattr(availMod, '_refreshNodeHealth', lambda name: False)
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), app=app,
                           nodesMod=nodesMod, availMod=availMod, repo=repo)


def test_nodes_list_has_no_model_status_by_default(webEnv):
    """R5-4 反转：默认响应不带 modelStatus/usableModels（精简形态）。"""
    resp = webEnv.client.get('/api/tasks/nodes', headers=H)
    assert resp.status_code == 200
    node = next(n for n in resp.get_json()['nodes'] if n['name'] == 'ai-xmyz')
    assert 'modelStatus' not in node and 'usableModels' not in node
    assert node['models'] == ['bad/m1', 'good/m2', 'idle/m3']
    assert node['modelSelectable'] is True
    assert resp.get_json()['modelProbeTimeoutSec'] == 30


def test_nodes_list_model_status_flag_returns_probed_only(webEnv):
    """/?modelStatus=1 才带，且只列已探测的（usable≠null）。"""
    resp = webEnv.client.get('/api/tasks/nodes?modelStatus=1', headers=H)
    node = next(n for n in resp.get_json()['nodes'] if n['name'] == 'ai-xmyz')
    assert node['modelStatus']['bad/m1']['usable'] is False; assert node['modelStatus']['bad/m1']['reason'] == 'timeout'
    assert node['modelStatus']['good/m2']['usable'] is True
    assert 'idle/m3' not in node['modelStatus']   # 没探测的不占字节
    assert node['usableModels'] == ['good/m2']


def test_create_task_rejects_known_unusable_model(webEnv):
    resp = webEnv.client.post('/api/tasks', headers=H, data=json.dumps({
        'prompt': 'x', 'node': 'ai-xmyz', 'cwd': '/tmp',
        'model': 'bad/m1'}), content_type='application/json')
    assert resp.status_code == 400
    body = resp.get_json()
    assert body['usableModels'] == ['good/m2']
    assert body['probedModelStatus']['usable'] is False; assert '探测超时' in body['error'] and '不可用' not in body['error']


def test_create_task_allows_unprobed_model(webEnv):
    """没探测过的（modelStatus 里没有条目）照常放行。"""
    resp = webEnv.client.post('/api/tasks', headers=H, data=json.dumps({
        'prompt': 'x', 'node': 'ai-xmyz', 'cwd': '/tmp',
        'model': 'idle/m3'}), content_type='application/json')
    assert resp.status_code == 202

def test_model_preflight_empty_and_cached_status_skip_probe(webEnv, monkeypatch):
    calls = []
    avail = {'modelStatus': {
        'good/m2': {'usable': True, 'checkedAt': 1, 'error': ''},
        'bad/m1': {'usable': False, 'checkedAt': 1, 'error': 'API Key 已过期'}},
        'usableModels': ['good/m2']}
    monkeypatch.setattr(webEnv.availMod, 'nodeModelStatus', lambda name: avail)
    monkeypatch.setattr(webEnv.availMod, 'probeNodeModels',
                        lambda name, models=None: calls.append((name, models)))
    assert webEnv.availMod.modelPreflight('ai-xmyz', '') == (
        None, {'modelStatus': {}, 'usableModels': []})
    assert webEnv.availMod.modelPreflight('ai-xmyz', 'good/m2') == (None, avail)
    err, got = webEnv.availMod.modelPreflight('ai-xmyz', 'bad/m1')
    assert '不可用' in err and 'API Key 已过期' in err and got == avail
    assert calls == []
def test_model_preflight_refreshes_fresh_cache_after_async_probe(monkeypatch):
    from modules import agent_nodes as nodes, model_availability as avail
    model = 'idle/m3'
    node = {'name': 'fake', 'url': 'http://unused', 'token': '', 'via': '',
            'remote': '', 'models': [model], 'model': model}
    monkeypatch.setattr(configMod, 'getAgentNodes', lambda: [node])
    monkeypatch.setattr(configMod, 'getLocalAgentNode', lambda: None)
    monkeypatch.setattr(configMod, 'getRemotes', lambda: [])
    monkeypatch.setattr(nodes, '_healthModels', {
        'at': time.monotonic(),
        'data': {'fake': {'models': [model], 'default': model,
                          'modelStatus': {}, 'usableModels': []}}})
    monkeypatch.setattr(nodes, '_healthModelsLock', threading.Lock())
    state = {'probed': False, 'healthReads': 0}
    calls = []
    def request(target, method, path, payload=None, timeout=30):
        calls.append((target['name'], method, path, payload))
        if method == 'POST' and path == '/api/probe-models':
            state['probed'] = True
            return 200, {'queued': 1, 'models': [model]}
        if method == 'GET' and path == '/health':
            state['healthReads'] += 1
            ready = state['probed'] and state['healthReads'] >= 2  # 首次空、二次就绪
            status = {model: {'usable': True, 'checkedAt': 2, 'error': ''}} if ready else {}
            return 200, {'models': [model], 'defaultModel': model,
                         'modelStatus': status, 'usableModels': [model] if ready else []}
        return 404, {}
    monkeypatch.setattr(nodes, 'nodeRequest', request)
    err, got = avail.modelPreflight('fake', model, timeoutSec=0.6)
    assert err is None
    assert (state['healthReads'] >= 2 and got['modelStatus'][model]['usable'] is True
            and nodes._healthModels['data']['fake']['modelStatus'][model]['usable'] is True)
    assert calls[0][1:] == ('POST', '/api/probe-models',
                            {'models': [model], 'timeout': 30}) and all(
        call[0] == 'fake' for call in calls)

@pytest.mark.parametrize('status', [404, 405])
def test_model_preflight_legacy_probe_endpoint_passes(webEnv, monkeypatch, status):
    calls = []
    monkeypatch.setattr(webEnv.availMod, 'nodeModelStatus',
                        lambda name: {'modelStatus': {}, 'usableModels': []})
    monkeypatch.setattr(webEnv.availMod, 'probeNodeModels',
                        lambda name, models=None: calls.append((name, models)) or (status, {}))
    assert webEnv.availMod.modelPreflight('ai-xmyz', 'idle/m3')[0] is None
    assert calls == [('ai-xmyz', ['idle/m3'])]

def test_model_preflight_local_disabled_503_is_compatibility(webEnv, monkeypatch):
    monkeypatch.setattr(configMod, 'getLocalAgentNodePort', lambda: 0)
    monkeypatch.setattr(webEnv.availMod, 'nodeModelStatus',
                        lambda name: {'modelStatus': {}, 'usableModels': []})
    calls = []
    monkeypatch.setattr(webEnv.availMod, 'probeNodeModels',
                        lambda name, models=None: calls.append((name, models)) or
                        (503, {'error': webEnv.availMod.LOCAL_PROBE_DISABLED_ERROR}))
    assert webEnv.availMod.modelPreflight('local', 'idle/m3')[0] is None
    assert calls == [('local', ['idle/m3'])]

@pytest.mark.parametrize('node,port,error', [
    ('remote', 0, '本机执行点未启用（localAgentNodePort=0），无法探测模型'),
    ('local', 1, '本机执行点未启用（localAgentNodePort=0），无法探测模型'),
    ('local', 0, '探测组件未初始化'),
])
def test_model_preflight_other_503_does_not_pass(webEnv, monkeypatch, node, port, error):
    monkeypatch.setattr(configMod, 'getLocalAgentNodePort', lambda: port)
    monkeypatch.setattr(webEnv.availMod, 'nodeModelStatus',
                        lambda name: {'modelStatus': {}, 'usableModels': []})
    monkeypatch.setattr(webEnv.availMod, 'probeNodeModels',
                        lambda name, models=None: (503, {'error': error}))
    err, _avail = webEnv.availMod.modelPreflight(node, 'idle/m3')
    assert 'HTTP 503' in err

def test_model_preflight_connection_error_does_not_pass(webEnv, monkeypatch):
    monkeypatch.setattr(webEnv.availMod, 'nodeModelStatus',
                        lambda name: {'modelStatus': {}, 'usableModels': []})
    def probe(node, models=None):
        raise OSError('connection refused')
    monkeypatch.setattr(webEnv.availMod, 'probeNodeModels', probe)
    err, _avail = webEnv.availMod.modelPreflight('local', 'idle/m3')
    assert '探测请求失败' in err and 'connection refused' in err

@pytest.mark.parametrize('scenario', [
    'cached-impl', 'cached-verify', 'undeclared', 'probe-false',
    'probe-true', 'timeout', 'legacy-404'])
def test_workitem_api_model_preflight(workitemEnv, monkeypatch, scenario):
    from modules import model_availability as avail, workitem_store
    workitemLogin(workitemEnv.client)
    makeRepo(workitemEnv.tmp, 'echo ok', 'echo ok', workitemEnv.monkeypatch)
    status = {'m1': True, 'm2': True}
    calls = []
    def nodeStatus(node):
        return {'modelStatus': {m: {'usable': v, 'checkedAt': 1,
                                    'error': '' if v else 'API Key 已过期'}
                                for m, v in status.items() if v is not None},
                'usableModels': [m for m, v in status.items() if v is True]}
    def probe(node, models=None):
        calls.append((node, models))
        if scenario in ('probe-false', 'probe-true'):
            status['m2'] = scenario == 'probe-true'
        return (404 if scenario == 'legacy-404' else 200), {}
    monkeypatch.setattr(avail, 'nodeModelStatus', nodeStatus)
    monkeypatch.setattr(avail, 'probeNodeModels', probe)
    if scenario.startswith('cached-'):
        status['m1' if scenario == 'cached-impl' else 'm2'] = False
    elif scenario.startswith('probe-') or scenario in ('timeout', 'legacy-404'):
        status['m2'] = None
    elif scenario == 'undeclared':
        monkeypatch.setattr(avail, 'nodeModelDecl',
                            lambda node='': {'name': node, 'models': ['m1'],
                                             'default': 'm1'})
    if scenario == 'timeout':
        monkeypatch.setattr(configMod, 'getModelProbeTimeoutSec', lambda: 1)
        clock = {'now': 0.0}
        monkeypatch.setattr(avail, 'time', SimpleNamespace(
            monotonic=lambda: clock['now'],
            sleep=lambda sec: clock.__setitem__('now', clock['now'] + sec)))
    resp = workitemCall(workitemEnv, 'post', '/api/workitems', {
        'projectId': 'p1', 'title': '模型预检', 'specText': 'x',
        'implModel': 'm1', 'verifyModel': 'm2', 'footprint': ['*.py']})
    if scenario in ('probe-true', 'legacy-404'):
        assert resp.status_code == 201, resp.get_json()
        assert len(workitem_store.repo.list()) == 1
        assert (workitemEnv.tmp / 'wt').is_dir()
    else:
        assert resp.status_code == 400, resp.get_json()
        body = resp.get_json()
        assert body['model'] == ('m1' if scenario == 'cached-impl' else 'm2')
        assert {'error', 'model', 'usableModels', 'probedModelStatus'} <= body.keys()
        if scenario == 'timeout':
            assert '探测超时(6s)' in body['error']
        if scenario.startswith('cached-'):
            assert body['probedModelStatus']['usable'] is False
        assert not (workitemEnv.tmp / 'wt').exists()
        assert workitem_store.repo.list() == [] and workitemEnv.stub.created == []
    if scenario in ('probe-false', 'probe-true', 'timeout', 'legacy-404'):
        assert calls == [('local', ['m2'])]
    else:
        assert calls == []

def test_probe_route_slim_response(webEnv, monkeypatch):
    """probe 响应只回 {node, queued, models, timeoutSec}，不带 modelStatus。"""
    calls = []
    def fakeProbe(name, models=None, timeoutSec=None):
        calls.append((name, models, timeoutSec))
        return 200, {'queued': len(models or []),
                     'models': list(models or []), 'timeoutSec': timeoutSec or 30,
                     'modelStatus': {'junk': '不该出现在响应里'}}
    monkeypatch.setattr(webEnv.availMod, 'probeNodeModels', fakeProbe)
    resp = webEnv.client.post('/api/tasks/nodes/ai-xmyz/probe', headers=H,
                              data=json.dumps({'models': ['a', 'b']}),
                              content_type='application/json')
    assert resp.status_code == 200
    assert resp.get_json() == {'node': 'ai-xmyz', 'queued': 2,
                               'models': ['a', 'b'], 'timeoutSec': 30}
    assert calls == [('ai-xmyz', ['a', 'b'], None)]
    # 缺省 models 透传 None（= 全量）；timeout 覆盖本次探测超时
    resp = webEnv.client.post('/api/tasks/nodes/ai-xmyz/probe', headers=H,
                              data=json.dumps({'timeout': 75}),
                              content_type='application/json')
    assert calls[-1] == ('ai-xmyz', None, 75)
    assert resp.get_json()['timeoutSec'] == 75
    resp = webEnv.client.post('/api/tasks/nodes/ai-xmyz/probe', headers=H,
                              data=json.dumps({'timeout': 601}),
                              content_type='application/json')
    assert resp.status_code == 400
    # 参数不合法 400
    resp = webEnv.client.post('/api/tasks/nodes/ai-xmyz/probe', headers=H,
                              data=json.dumps({'models': 'bad'}),
                              content_type='application/json')
    assert resp.status_code == 400


def test_probe_route_passes_through_upstream_404(webEnv, monkeypatch):
    monkeypatch.setattr(webEnv.availMod, 'probeNodeModels',
                        lambda n, m=None, timeoutSec=None:
                        (404, {'error': '节点不存在'}))
    resp = webEnv.client.post('/api/tasks/nodes/ghost/probe', headers=H,
                              data='{}', content_type='application/json')
    assert resp.status_code == 404
    body = resp.get_json()
    assert body['node'] == 'ghost' and body['queued'] == 0


# ---------------------------------------------------------------- 自动探测关闭

def test_nudge_disabled_by_default(webEnv, monkeypatch):
    """modelProbe=false（缺省）：nudge 直接返回，绝不发起任何探测请求。"""
    calls = []
    monkeypatch.setattr(webEnv.availMod, 'autoProbeEnabled', lambda: False)
    def noRequest(*a, **k):
        calls.append(a)
        raise AssertionError('默认配置不允许发起探测请求')
    monkeypatch.setattr(webEnv.nodesMod, 'nodeRequest', noRequest)
    webEnv.availMod.nudgeDefaultProbes(
        {'ai-xmyz': {'models': ['m'], 'default': 'd/1',
                     'modelStatus': {}, 'usableModels': []}})
    assert calls == []


def test_nudge_enabled_sends_default_and_recent(webEnv, monkeypatch):
    """modelProbe=true：web 把 default + 近 7 天用过的推给节点（用配置超时）。"""
    got = []
    monkeypatch.setattr(webEnv.availMod, 'autoProbeEnabled', lambda: True)
    monkeypatch.setattr(webEnv.availMod, 'recentTaskModels',
                        lambda name, **k: ['used/7d'])
    monkeypatch.setattr(webEnv.nodesMod, 'nodeRequest',
                        lambda node, method, path, payload, timeout=5:
                        got.append((node['name'], path, payload)) or (200, {}))
    monkeypatch.setattr(webEnv.availMod, '_lastNudge', 0.0)
    webEnv.availMod.nudgeDefaultProbes(
        {'ai-xmyz': {'models': [], 'default': 'd/1',
                     'modelStatus': {}, 'usableModels': []}})
    assert got == [('ai-xmyz', '/api/probe-models',
                    {'models': ['d/1', 'used/7d'], 'timeout': 30})]


def test_node_startup_makes_zero_probe_calls(tmp_path, monkeypatch):
    """「默认配置下启动后不会发起任何 kimi -p 调用」的直接证据：
    node 进程起来后 1.5s 内，假 kimi 的调用日志必须是空的。"""
    import socket
    import subprocess
    import time
    import urllib.request
    log = tmp_path / 'kimi-calls.log'
    log.write_text('', encoding='utf-8')
    kimi = tmp_path / 'fake-kimi.cmd'
    kimi.write_text('@echo off\r\necho %* >> "%KIMI_PROBE_LOG%"\r\nexit /b 0\r\n',
                    encoding='utf-8')
    home = tmp_path / 'home'          # 有声明模型+default：旧代码会去探测，
    home.mkdir()                      # 新代码（R5-4）必须一个都不碰
    kc = home / '.kimi-code'
    kc.mkdir()
    (kc / 'config.toml').write_text(
        'default_model = "fake-plan/m1"\n\n[models]\n"fake-plan/m1" = {}\n',
        encoding='utf-8')
    env = dict(os.environ)
    env['USERPROFILE'] = str(home)
    env['KIMI_PROBE_LOG'] = str(log)
    tokenFile = tmp_path / 'node.token'
    tokenFile.write_text('t' * 20, encoding='utf-8')
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    proc = subprocess.Popen(
        [sys.executable, 'agent_node.py', '--port', str(port),
         '--token-file', str(tokenFile), '--kimi', str(kimi),
         '--data', str(tmp_path / 'data')],
        cwd=NODE_DIR, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with opener.open('http://127.0.0.1:%d/health' % port,
                                 timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        time.sleep(1.5)               # 给（不该存在的）自动探测留时间
        assert log.read_text(encoding='utf-8') == ''
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
