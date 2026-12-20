# -*- coding: utf-8 -*-
"""执行点设置 API：CRUD、校验、令牌不回显、连通测试与 SSH 隧道接线。"""
import hashlib
import json
from types import SimpleNamespace

import pytest

import config
from modules import agent_nodes, sensitive_values, settings

TOKEN = 'node-token-' + 'a' * 24
LOCAL_TOKEN = 'local-node-token-' + 'b' * 20
HOST = {'id': 'h1', 'name': '跳板机', 'host': '10.0.0.8', 'port': 22}


@pytest.fixture()
def cfgfile(tmp_path, monkeypatch):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({
        'port': 6788, 'password': 'test', 'localAgentNodePort': 8622,
        'localAgentNodeModels': ['local-model'], 'localAgentNodeModel': 'local-model',
        'localAgentNodeMaxRunning': 3,
    }), encoding='utf-8')
    monkeypatch.setattr(config, 'CONFIG_PATH', str(path))
    monkeypatch.setattr(config, 'getAgentNodeToken', lambda: LOCAL_TOKEN)
    monkeypatch.setattr(settings.ssh_hosts, 'repo', SimpleNamespace(all=lambda: [HOST]))
    token_file = tmp_path / 'node-token'
    token_file.write_text('', encoding='utf-8')
    monkeypatch.setattr(sensitive_values, 'TOKEN_FILE', str(token_file))
    monkeypatch.setattr(sensitive_values, '_cache', {'key': None, 'pairs': ()})
    monkeypatch.setattr(sensitive_values, '_statCache', {'at': 0.0})
    config._cache.update(mtime=None, data=None)
    yield path
    config._cache.update(mtime=None, data=None)


@pytest.fixture()
def client():
    from app import app
    app.config.update(TESTING=True)
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        yield c


def payload(**changes):
    body = {'name': '节点A', 'url': 'http://10.0.0.2:8622/', 'token': TOKEN,
            'via': '', 'remote': '', 'models': ['m1', 'm1', ' m2 '],
            'model': 'm1', 'maxRunning': 2}
    body.update(changes)
    return body


def create(client, **changes):
    return client.post('/api/settings/agent-nodes', json=payload(**changes))


def test_set_agent_nodes_preserves_other_keys_and_shape(cfgfile):
    config.setAgentNodes([payload()])
    assert config.getAgentNodes() == [{
        'name': '节点A', 'url': 'http://10.0.0.2:8622', 'token': TOKEN,
        'via': '', 'remote': '', 'models': ['m1', 'm2'], 'model': 'm1',
        'maxRunning': 2,
    }]
    stored = json.loads(cfgfile.read_text(encoding='utf-8'))
    assert stored['port'] == 6788 and stored['password'] == 'test'
    assert stored['localAgentNodePort'] == 8622


def test_get_returns_local_and_remote_without_tokens(client, cfgfile):
    config.setAgentNodes([payload()])
    response = client.get('/api/settings/agent-nodes')
    assert response.status_code == 200
    body = response.get_json()
    assert body['local']['name'] == 'local'
    assert body['local']['tokenSet'] is True
    assert body['nodes'][0]['tokenSet'] is True
    assert body['nodes'][0]['models'] == ['m1', 'm2']
    assert body['machines'] == [{'id': 'h1', 'name': '跳板机'}]
    assert set(body['nodes'][0]) == {
        'name', 'url', 'via', 'remote', 'models', 'model', 'maxRunning', 'tokenSet',
    }
    raw = response.get_data(as_text=True)
    assert TOKEN not in raw and LOCAL_TOKEN not in raw


def test_create_roundtrip_and_response_never_echoes_token(client, cfgfile):
    response = create(client)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['node']['tokenSet'] is True
    assert TOKEN not in response.get_data(as_text=True)
    assert config.getAgentNodes()[0]['token'] == TOKEN
    assert TOKEN not in sensitive_values.redactText('value=' + TOKEN)


def test_duplicate_name_returns_409(client, cfgfile):
    assert create(client).status_code == 200
    response = create(client, url='http://10.0.0.3:8622')
    assert response.status_code == 409
    assert '重复' in response.get_json()['error']
    assert len(config.getAgentNodes()) == 1


@pytest.mark.parametrize('name', ['local', 'LOCAL'])
def test_local_reserved_name_rejected_on_create_and_update(client, cfgfile, name):
    response = create(client, name=name)
    assert response.status_code == 409
    assert '保留名' in response.get_json()['error']
    assert config.getAgentNodes() == []

    assert create(client).status_code == 200
    response = client.patch('/api/settings/agent-nodes/节点A', json={'name': name})
    assert response.status_code == 409
    assert '保留名' in response.get_json()['error']
    assert config.getAgentNodes()[0]['name'] == '节点A'


@pytest.mark.parametrize('changes', [
    {'name': ''}, {'name': 'x' * 25}, {'name': 'bad\nname'},
    {'url': 'ftp://10.0.0.2:8622'}, {'url': 'http://'},
    {'url': 'http://a b:8622'}, {'via': 'missing-host'},
    {'remote': '10.0.0.2'}, {'remote': '10.0.0.2:70000'},
    {'maxRunning': -1}, {'maxRunning': 1.5}, {'maxRunning': True},
    {'maxRunning': '2'}, {'token': 123}, {'models': 'm1'},
])
def test_create_validation_rejects_bad_input(client, cfgfile, changes):
    response = create(client, **changes)
    assert response.status_code == 400, changes
    assert response.get_json()['error']
    assert config.getAgentNodes() == []


def test_update_blank_or_missing_token_preserves_and_new_token_replaces(client, cfgfile):
    assert create(client).status_code == 200
    response = client.patch('/api/settings/agent-nodes/节点A', json={
        'url': 'http://10.0.0.4:8622', 'token': '', 'maxRunning': None,
    })
    assert response.status_code == 200
    assert config.getAgentNodes()[0]['token'] == TOKEN
    assert config.getAgentNodes()[0]['maxRunning'] is None
    assert TOKEN not in response.get_data(as_text=True)

    response = client.put('/api/settings/agent-nodes/节点A', json={'model': 'm2'})
    assert response.status_code == 200
    assert config.getAgentNodes()[0]['token'] == TOKEN

    replacement = 'replacement-' + 'c' * 24
    response = client.patch('/api/settings/agent-nodes/节点A', json={'token': replacement})
    assert response.status_code == 200
    assert config.getAgentNodes()[0]['token'] == replacement
    assert replacement not in response.get_data(as_text=True)


def test_update_rename_duplicate_and_missing(client, cfgfile):
    assert create(client).status_code == 200
    assert create(client, name='节点B').status_code == 200
    response = client.patch('/api/settings/agent-nodes/节点A', json={'name': '节点B'})
    assert response.status_code == 409
    assert client.patch('/api/settings/agent-nodes/nope', json={'model': 'x'}).status_code == 404
    assert client.delete('/api/settings/agent-nodes/nope').status_code == 404


def test_delete_roundtrip(client, cfgfile):
    assert create(client).status_code == 200
    response = client.delete('/api/settings/agent-nodes/节点A')
    assert response.status_code == 200
    assert config.getAgentNodes() == []
    assert client.delete('/api/settings/agent-nodes/节点A').status_code == 404


def test_saved_node_test_success(client, cfgfile, monkeypatch):
    config.setAgentNodes([payload()])
    calls = []

    def fakeRequest(node, method, path, timeout=30, retry=True):
        calls.append((node, method, path, timeout, retry))
        return 200, {'models': ['m1', 'm2'], 'defaultModel': 'm2', 'os': 'windows',
                     'shells': ['bash', 'powershell'], 'defaultCwd': r'C:\work'}

    monkeypatch.setattr(agent_nodes, 'nodeRequest', fakeRequest)
    response = client.post('/api/settings/agent-nodes/test', json={'name': '节点A'})
    assert response.status_code == 200
    body = response.get_json()
    assert body == {'ok': True, 'models': ['m1', 'm2'], 'defaultModel': 'm2',
                    'modelCount': 2, 'os': 'windows',
                    'shells': ['bash', 'powershell'], 'defaultCwd': r'C:\work',
                    'error': None}
    assert calls[0][1:] == ('GET', '/health', 8, False)
    assert calls[0][0]['token'] == TOKEN
    assert TOKEN not in response.get_data(as_text=True)


def test_test_failure_is_structured_and_redacts_token(client, cfgfile, monkeypatch):
    config.setAgentNodes([payload()])

    def fakeRequest(*args, **kwargs):
        raise RuntimeError('boom ' + TOKEN)

    monkeypatch.setattr(agent_nodes, 'nodeRequest', fakeRequest)
    response = client.post('/api/settings/agent-nodes/test', json={'name': '节点A'})
    assert response.status_code == 200
    body = response.get_json()
    assert body['ok'] is False and body['modelCount'] == 0
    assert TOKEN not in response.get_data(as_text=True)
    assert '<redacted:' in body['error']


def test_test_http_failure_uses_node_error_without_leaking_token(client, cfgfile, monkeypatch):
    config.setAgentNodes([payload()])
    monkeypatch.setattr(agent_nodes, 'nodeRequest',
                        lambda *a, **k: (401, {'error': 'bad token ' + TOKEN}))
    response = client.post('/api/settings/agent-nodes/test', json={'name': '节点A'})
    body = response.get_json()
    assert response.status_code == 200 and body['ok'] is False
    assert 'HTTP 401' in body['error']
    assert TOKEN not in response.get_data(as_text=True)


def test_test_accepts_unsaved_connection_fields(client, cfgfile, monkeypatch):
    monkeypatch.setattr(agent_nodes, 'nodeRequest',
                        lambda *a, **k: (200, {'models': ['x'], 'defaultModel': 'x'}))
    response = client.post('/api/settings/agent-nodes/test', json={
        'url': 'http://10.0.0.9:8622', 'token': TOKEN,
    })
    assert response.status_code == 200
    assert response.get_json()['ok'] is True
    assert config.getAgentNodes() == []


def test_test_with_via_uses_existing_tunnel_path(client, cfgfile, monkeypatch):
    config.setAgentNodes([payload(via='h1', remote='127.0.0.1:8622')])
    tunnel_calls, http_calls = [], []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({'models': ['m1'], 'defaultModel': 'm1'}).encode('utf-8')

    def fakeTunnel(node):
        tunnel_calls.append(node)
        return 43210

    def fakeOpen(req, timeout=30):
        http_calls.append((req.full_url, timeout, dict(req.headers)))
        return Response()

    monkeypatch.setattr(agent_nodes, 'tunnelPort', fakeTunnel)
    monkeypatch.setattr(agent_nodes._opener, 'open', fakeOpen)
    response = client.post('/api/settings/agent-nodes/test', json={'name': '节点A'})
    assert response.status_code == 200 and response.get_json()['ok'] is True
    assert tunnel_calls[0]['via'] == 'h1'
    assert http_calls[0][0] == 'http://127.0.0.1:43210/health'
    assert http_calls[0][1] == 8
    assert TOKEN not in response.get_data(as_text=True)


def test_agent_node_settings_auth_allows_only_full_tokens(client, cfgfile):
    full = 'full-token-' + 'd' * 24
    limited = 'limited-token-' + 'e' * 24
    config.setAgentTokens([
        {'id': 'f', 'name': 'full', 'tokenHash': hashlib.sha256(full.encode()).hexdigest()},
        {'id': 's', 'name': 'share', 'scopes': ['share'],
         'tokenHash': hashlib.sha256(limited.encode()).hexdigest()},
    ])
    from app import app
    fresh = app.test_client()
    assert fresh.get('/api/settings/agent-nodes').status_code == 401
    assert fresh.get('/api/settings/agent-nodes',
                      headers={'X-Agent-Token': full}).status_code == 200
    assert fresh.get('/api/settings/agent-nodes',
                      headers={'X-Agent-Token': limited}).status_code == 403
