# -*- coding: utf-8 -*-
"""联邦成员内执行点：复合寻址、发现、代理、建卡与执行镜像。"""
import hashlib
import json
import threading
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import agent_nodes, events as eventsMod, model_availability, node_path
from modules import task_inputs, task_node, task_permission
from modules import tasks_api, tasks_federation as fedMod, tasks_runner as runner
from modules import tasks_store as store
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'n' * 24
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
H = {'X-Agent-Token': TOKEN}
MEMBER = {'id': 'xmu1', 'name': 'XMU', 'base': 'http://member.invalid',
          'token': 'member-secret', 'terminal': True, 'apps': [],
          'files': True, 'filesWrite': True, 'models': [], 'model': '',
          'maxRunning': 3}
DOWN = dict(MEMBER, id='down1', name='DOWN', base='http://down.invalid')
NODE = {'name': 'codexmu', 'kind': 'agent', 'via': '',
        'models': ['m-fast', 'm-strong'], 'defaultModel': 'm-fast',
        'modelSelectable': True,
        'modelEfforts': {'m-fast': ['low', 'high'], 'm-strong': ['max']},
        'os': 'linux', 'shells': ['bash', 'sh'], 'cwdRoots': ['/srv/app'],
        'defaultCwd': '/srv/app', 'modelStatus': {
            'm-fast': {'usable': True, 'checkedAt': 1, 'error': ''}},
        'usableModels': ['m-fast']}
LOCAL = {'name': 'local', 'kind': 'local', 'models': [], 'defaultModel': '',
         'os': 'linux', 'shells': ['bash', 'sh']}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens', lambda: [
        {'id': 't1', 'name': '测试智能体', 'tokenHash': TOKEN_HASH}])
    monkeypatch.setattr(configMod, 'getAgentNodes', lambda: [])
    monkeypatch.setattr(configMod, 'getLocalAgentNode', lambda: None)
    monkeypatch.setattr(configMod, 'getRemotes', lambda: [dict(MEMBER), dict(DOWN)])
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    monkeypatch.setattr(tasks_api.runner, '_startTask', lambda t, m: None)
    monkeypatch.setattr(agent_nodes, '_healthModels',
                        {'at': time.monotonic(), 'data': {}})
    calls = []

    def memberCall(member, method, path, payload=None, timeout=20):
        calls.append({'member': member['name'], 'method': method, 'path': path,
                      'payload': payload, 'timeout': timeout})
        if member['name'] == 'DOWN':
            raise TimeoutError('member offline')
        if method == 'GET' and path in ('/api/tasks/nodes', '/api/tasks/nodes?modelStatus=1'):
            node = dict(NODE)
            if path == '/api/tasks/nodes':
                node.pop('modelStatus', None)
                node.pop('usableModels', None)
            return 200, {'nodes': [dict(LOCAL), node]}
        if method == 'GET' and path.endswith('/health'):
            return 200, {'ok': True, 'models': ['m-fast'], 'defaultModel': 'm-fast'}
        if method == 'POST' and path.endswith('/probe'):
            return 200, {'node': 'codexmu', 'queued': 1, 'models': ['m-fast']}
        if method == 'POST' and path == '/api/tasks':
            return 202, {'task': {'id': 'peer-task'}}
        if method == 'GET' and path.startswith('/api/tasks/peer-task'):
            return 200, {'status': 'waiting', 'events': []}
        return 404, {'error': 'not found'}

    monkeypatch.setattr(fedMod, '_memberCall', memberCall)
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), repo=repo, calls=calls,
                           tmp=tmp_path, monkeypatch=monkeypatch)


def create(env, body):
    return env.client.post('/api/tasks', headers=H, data=json.dumps(body),
                           content_type='application/json')


def test_nodes_list_discovers_member_agents_and_skips_unreachable(env):
    resp = env.client.get('/api/tasks/nodes', headers=H)
    assert resp.status_code == 200
    by_name = {n['name']: n for n in resp.get_json()['nodes']}
    assert 'XMU' in by_name and 'DOWN' in by_name
    assert 'DOWN/codexmu' not in by_name and 'XMU/local' not in by_name
    node = by_name['XMU/codexmu']
    assert node['kind'] == 'federation-agent' and node['member'] == 'XMU'
    assert node['via'] == 'federation' and node['hint']
    assert node['models'] == ['m-fast', 'm-strong']
    assert node['defaultModel'] == 'm-fast' and node['modelSelectable'] is True
    assert node['modelEfforts']['m-fast'] == ['low', 'high']
    assert node['os'] == 'linux' and node['shells'] == ['bash', 'sh']
    assert node['cwdRoots'] == ['/srv/app'] and node['defaultCwd'] == '/srv/app'
    assert all(c['timeout'] <= 5 for c in env.calls if c['member'] == 'XMU')


def test_nodes_model_status_and_refresh_cache_use_composite_name(env):
    resp = env.client.get('/api/tasks/nodes?modelStatus=1', headers=H)
    node = next(n for n in resp.get_json()['nodes'] if n['name'] == 'XMU/codexmu')
    assert node['modelStatus']['m-fast']['usable'] is True
    assert node['usableModels'] == ['m-fast']
    assert any(c['path'] == '/api/tasks/nodes?modelStatus=1' for c in env.calls)
    agent_nodes._refreshHealthModels(rounds=1, interval=0)
    assert agent_nodes.nodeModelsFor('XMU/codexmu') == (['m-fast', 'm-strong'], 'm-fast')
    assert agent_nodes.nodeModelDecl('XMU/codexmu')['default'] == 'm-fast'
    assert agent_nodes.nodeModelEffortsMap('XMU/codexmu')['m-strong'] == ['max']
    assert node_path.nodePlatform('XMU/codexmu')['cwdRoots'] == ['/srv/app']


def test_plain_member_lookup_preserves_cached_model_status(env):
    agent_nodes.cacheNodeInfo('XMU/codexmu', NODE)
    resp = create(env, {'prompt': 'x', 'node': 'XMU/codexmu', 'cwd': '/srv/app'})
    assert resp.status_code == 202
    status = model_availability.nodeModelStatus('XMU/codexmu')
    assert status['modelStatus']['m-fast']['usable'] is True
    assert status['usableModels'] == ['m-fast']
    probe_status, _payload = model_availability.probeNodeModels(
        'XMU/codexmu', ['m-fast'])
    assert probe_status == 200
    status = model_availability.nodeModelStatus('XMU/codexmu')
    assert status['modelStatus']['m-fast']['usable'] is True
    assert status['usableModels'] == ['m-fast']
    agent_nodes.cacheNodeInfo('XMU/codexmu',
                              dict(NODE, modelStatus={}, usableModels=[]))
    assert model_availability.nodeModelStatus('XMU/codexmu')['modelStatus'] == {}


def test_composite_health_and_probe_proxy_to_internal_node(env):
    health = env.client.get('/api/tasks/nodes/XMU/codexmu/health', headers=H)
    assert health.status_code == 200 and health.get_json()['ok'] is True
    probe = env.client.post('/api/tasks/nodes/XMU/codexmu/probe', headers=H,
                            json={'models': ['m-fast']})
    assert probe.status_code == 200 and probe.get_json()['queued'] == 1
    assert any(c['path'] == '/api/tasks/nodes/codexmu/health' for c in env.calls)
    call = next(c for c in env.calls if c['path'].endswith('/codexmu/probe'))
    assert call['method'] == 'POST' and call['payload'] == {'models': ['m-fast'], 'timeout': 30}


def test_composite_default_cwd_and_probe_timeout(env):
    resp = create(env, {'prompt': 'x', 'node': 'XMU/codexmu'})
    assert resp.status_code == 202, resp.get_json()
    task = resp.get_json()['task']
    assert task['cwd'] == '/srv/app'
    with env.repo.lock:
        assert env.repo.get(task['id'])['cwdSource'] == 'node-default'
    probe = env.client.post('/api/tasks/nodes/XMU/codexmu/probe', headers=H,
                            json={'models': ['m-fast'], 'timeout': 75})
    assert probe.status_code == 200 and probe.get_json()['timeoutSec'] == 75


def test_composite_unknown_member_or_node_is_404_with_hints(env):
    resp = env.client.get('/api/tasks/nodes/GHOST/codexmu/health', headers=H)
    assert resp.status_code == 404 and 'GHOST' in resp.get_json()['error']
    assert 'XMU/codexmu' not in resp.get_json()['nodes']
    env.calls.clear()
    resp = env.client.get('/api/tasks/nodes/XMU/missing/health', headers=H)
    assert resp.status_code == 404 and 'missing' in resp.get_json()['error']
    assert 'XMU/codexmu' in resp.get_json()['nodes']


def test_composite_unreachable_member_is_502(env, monkeypatch):
    def offline(*a, **k):
        raise TimeoutError('timed out')
    monkeypatch.setattr(fedMod, '_memberCall', offline)
    resp = env.client.get('/api/tasks/nodes/XMU/codexmu/health', headers=H)
    assert resp.status_code == 502 and resp.get_json()['ok'] is False
    assert 'timed out' in resp.get_json()['error']


def test_create_validates_member_node_model_effort_and_cwd(env):
    unknown = create(env, {'prompt': 'x', 'node': 'GHOST/codexmu', 'cwd': '/srv/app'})
    assert unknown.status_code == 400 and 'GHOST' in unknown.get_json()['error']
    missing = create(env, {'prompt': 'x', 'node': 'XMU/missing', 'cwd': '/srv/app'})
    assert missing.status_code == 400 and 'XMU/codexmu' in missing.get_json()['nodes']
    no_cwd = create(env, {'prompt': 'x', 'node': 'XMU/codexmu'})
    assert no_cwd.status_code == 202 and no_cwd.get_json()['task']['cwd'] == '/srv/app'
    bad_model = create(env, {'prompt': 'x', 'node': 'XMU/codexmu',
                             'cwd': '/srv/app', 'model': 'nope'})
    assert bad_model.status_code == 400 and bad_model.get_json()['models'] == NODE['models']
    bad_effort = create(env, {'prompt': 'x', 'node': 'XMU/codexmu',
                              'cwd': '/srv/app', 'model': 'm-fast', 'effort': 'medium'})
    assert bad_effort.status_code == 400 and bad_effort.get_json()['efforts'] == ['low', 'high']
    bad_os = create(env, {'prompt': 'x', 'node': 'XMU/codexmu', 'cwd': r'C:\work'})
    assert bad_os.status_code == 400 and 'linux' in bad_os.get_json()['error']
    outside = create(env, {'prompt': 'x', 'node': 'XMU/codexmu', 'cwd': '/other'})
    assert outside.status_code == 400 and '/srv/app' in outside.get_json()['error']


def test_create_accepts_member_id_and_records_canonical_composite(env):
    resp = create(env, {'prompt': 'x', 'node': 'xmu1/codexmu',
                        'cwd': '/srv/app/a', 'model': 'm-fast', 'effort': 'high'})
    assert resp.status_code == 202, resp.get_data(as_text=True)
    task = resp.get_json()['task']
    assert task['node'] == 'XMU/codexmu' and task['cwd'] == '/srv/app/a'
    assert task['modelEffective'] == 'm-fast' and task['effort'] == 'high'
    assert agent_nodes.nodeModelsFor('xmu1/codexmu') == (NODE['models'], 'm-fast')
    assert node_path.nodeDefaultCwd('xmu1/codexmu') == '/srv/app'
    listed = env.client.get('/api/tasks', headers=H).get_json()['nodes']
    assert sum(n['name'] == 'XMU/codexmu' for n in listed) == 1
    assert all(n['name'] != 'xmu1/codexmu' for n in listed)


def test_composite_limit_and_task_nodes_count(env, monkeypatch):
    monkeypatch.setattr(configMod, 'getRemotes',
                        lambda: [dict(MEMBER, maxRunning=1), dict(DOWN)])
    first = create(env, {'prompt': 'one', 'node': 'XMU/codexmu', 'cwd': '/srv/app'})
    assert first.status_code == 202
    tid = first.get_json()['task']['id']
    with env.repo.lock:
        env.repo.get(tid)['status'] = 'running'
        env.repo.save()
    over = create(env, {'prompt': 'two', 'node': 'XMU/codexmu', 'cwd': '/srv/app'})
    assert over.status_code == 429 and over.get_json()['running'] == 1
    listed = env.client.get('/api/tasks', headers=H).get_json()
    row = next(n for n in listed['nodes'] if n['name'] == 'XMU/codexmu')
    assert row == {'name': 'XMU/codexmu', 'running': 1, 'limit': 1}
    assert runner.limitFor('XMU/codexmu') == 1
    assert agent_nodes.executionKind('XMU/codexmu') == 'federation'


def test_client_start_forwards_internal_node_and_other_parameters(env, monkeypatch):
    class DummyThread:
        def __init__(self, *a, **k):
            pass
        def start(self):
            pass
    monkeypatch.setattr(fedMod.threading, 'Thread', DummyThread)
    client = fedMod.FederationTaskClient(
        cwd='/srv/app', member='XMU', target_node='codexmu', first_prompt='hello',
        model='m-fast', effort='high', policy={'default': 'ask'},
        kimi_session_id='session_x', fork=False, expects='impl')
    assert client.start() == 'peer-task'
    call = next(c for c in env.calls if c['method'] == 'POST' and c['path'] == '/api/tasks')
    assert call['payload'] == {
        'prompt': 'hello', 'mode': 'auto', 'model': 'm-fast', 'effort': 'high',
        'policy': {'default': 'ask'}, 'kimiSessionId': 'session_x', 'fork': False,
        'expects': 'impl', 'node': 'codexmu'}
    client.close()


def test_client_mirrors_events_results_permissions_and_lifecycle(env, monkeypatch):
    class DummyThread:
        def __init__(self, *a, **k):
            pass
        def start(self):
            pass
    monkeypatch.setattr(fedMod.threading, 'Thread', DummyThread)
    updates, results, permissions, calls = [], [], [], []
    client = fedMod.FederationTaskClient(
        cwd='/srv/app', member='XMU', target_node='codexmu', first_prompt='hello',
        on_update=updates.append, on_result=results.append,
        on_permission=lambda params, rid: permissions.append(rid) or 'allow')
    monkeypatch.setattr(client, '_call', lambda method, path, payload=None, timeout=20:
                        calls.append((method, path, payload)) or (
                            (202, {'task': {'id': 'peer-task'}}) if path == '/api/tasks'
                            else (200, {'ok': True})))
    client.start()
    client._mirror({'type': 'assistant', 'text': 'working'})
    client._mirror({'type': 'result', 'rid': 'r1', 'result': {'summary': 'done'}})
    client._mirror({'type': 'permission_request', 'requestId': 'p1', 'callId': 'c1',
                    'title': 'Bash', 'args': 'ls', 'options': []})
    assert updates[0]['content']['text'] == 'working'
    assert results[0]['rid'] == 'r1' and permissions == ['p1']
    assert any(path == '/api/tasks/peer-task/permission' for _m, path, _p in calls)
    client.cancel()
    client.shutdown()
    client.close()
    assert any(path.endswith('/peer-task/cancel') for _m, path, _p in calls)
    assert any(path.endswith('/peer-task/close') for _m, path, _p in calls)


def test_client_factory_targets_member_internal_node(env):
    task = {'node': 'XMU/codexmu', 'prompt': 'x', 'model': 'm-fast'}
    client = agent_nodes.clientFactoryFor(task)(cwd='/srv/app')
    assert isinstance(client, fedMod.FederationTaskClient)
    assert client.member == 'XMU' and client.target_node == 'codexmu'
    client.close()


def test_parser_never_falls_back_for_malformed_composite(env):
    assert task_node.federationNodeParts('XMU/codexmu') == ('XMU', 'codexmu')
    assert task_node.federationNodeParts('local') is None
    assert task_node.federationNodeParts('XMU/') == ('XMU', '')
    resp = create(env, {'prompt': 'x', 'node': 'XMU/', 'cwd': '/srv/app'})
    assert resp.status_code == 400 and 'XMU/' in resp.get_json()['error']


def test_composite_attachments_route_through_member_with_internal_node_os(env, monkeypatch):
    agent_nodes.cacheNodeInfo('XMU/codexmu', NODE)
    kind, member = task_inputs._route('XMU/codexmu')
    assert kind == 'federation' and member['name'] == 'XMU'
    assert task_inputs.dirFor('XMU/codexmu', '/srv/app', 't1') == \
        '/srv/app/.deskport-inputs/t1'

    class FakeFedTarget:
        def __init__(self, member):
            self.member = member
            self.name = member['name']
            self.pm = None
        def info(self):
            return {}
        def join(self, *parts):
            return self.pm.join(*[str(p) for p in parts if str(p)])
        def realpath(self, path):
            return self.pm.normpath(path)
        def maxMB(self):
            return 10
        def isdir(self, path):
            return True
        def ensureDir(self, path):
            return True
        def putBytes(self, raw, name, directory, track=False):
            return self.join(directory, name)
        def cleanup(self, base, made):
            return []
        def close(self):
            pass

    monkeypatch.setattr(task_inputs, 'FedTarget', FakeFedTarget)
    out = task_inputs.deliver(
        'XMU/codexmu', '/srv/app', 't1',
        attachments=[{'name': 'a.txt', 'contentB64': 'YQ=='}])
    assert out == {'dir': '/srv/app/.deskport-inputs/t1',
                   'paths': ['/srv/app/.deskport-inputs/t1/a.txt']}


def test_composite_permission_skips_hub_policy_like_other_federation_tasks(env):
    task = {'id': 'peer-perm', 'node': 'XMU/codexmu', 'status': 'running',
            'workspace': '/srv/app', 'seq': 0, 'events': [],
            'policy': {'allowCommands': ['.'], 'allowPaths': [],
                       'denyCommands': [], 'default': 'allow', 'timeoutSec': 1}}
    with env.repo.lock:
        env.repo.put(task)
    agent = {'perm': None, 'permDecision': None,
             'permEvent': threading.Event(), 'queue': None}

    def approve():
        for _ in range(100):
            if agent.get('perm'):
                agent['permDecision']['value'] = 'opt-allow'
                agent['permEvent'].set()
                return
            time.sleep(0.01)

    threading.Thread(target=approve, daemon=True).start()
    params = {'toolCall': {'toolCallId': 'c-peer', 'title': 'Bash',
                           'kind': 'execute', 'rawInput': {'command': 'echo hi'}},
              'options': [{'optionId': 'opt-allow', 'name': '允许',
                           'kind': 'allow_once'}]}
    value = task_permission.handleAcpPermission(task, agent, params, 'req-peer')
    assert value == 'opt-allow'
    types = [e.get('type') for e in task.get('events') or []]
    assert 'permission_request' in types and 'auto_approved' not in types
