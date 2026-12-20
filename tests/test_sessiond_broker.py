# -*- coding: utf-8 -*-
"""sessiond front / broker 拆分的配置、发现与代理回归。"""
import importlib
import json
import sys

import config
import modules.internal_api as internal_api


def _load(name, kind, monkeypatch):
    monkeypatch.setattr(sys, 'argv', [name + '.py', kind])
    return importlib.import_module(name)


def test_broker_token_and_port_path(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'statePath', lambda name: str(tmp_path / name))
    token = config.getSessiondBrokerToken('local')
    assert len(token) == 48
    assert config.getSessiondBrokerToken('local') == token
    assert config.sessiondBrokerPortPath('ssh').replace('\\', '/').endswith(
        'sessiond-brokers/ssh.port')


def test_broker_base_reads_port_file(tmp_path, monkeypatch):
    path = tmp_path / 'sessiond-brokers' / 'local.port'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'port': 4321}), encoding='utf-8')
    monkeypatch.setattr(config, 'sessiondBrokerPortPath', lambda kind: str(path))
    assert internal_api.brokerBase('local') == 'http://127.0.0.1:4321'
    assert internal_api.brokerWsUrl('local', 'replay=1') == \
        'ws://127.0.0.1:4321/ws/terminal?replay=1'


def test_broker_writes_port_file(tmp_path, monkeypatch):
    mod = _load('session_broker', 'local', monkeypatch)
    path = tmp_path / 'sessiond-brokers' / 'local.port'
    monkeypatch.setattr(config, 'sessiondBrokerPortPath', lambda kind: str(path))
    mod._writePortFile(4567)
    data = json.loads(path.read_text(encoding='utf-8'))
    assert data['port'] == 4567
    assert data['kind'] == 'local'
    assert data['caps'] == internal_api.CAPS
    assert data['proto'] == internal_api.PROTO
    assert data['pid']


def test_front_proxies_sessions_and_health(tmp_path, monkeypatch):
    mod = _load('sessiond', 'local', monkeypatch)
    monkeypatch.setattr(config, 'getSessiondToken', lambda kind: 'front-token')
    monkeypatch.setattr(mod, '_brokerBase', lambda: 'http://127.0.0.1:9999')

    class Resp:
        status_code = 200
        text = ''

        def json(self):
            return {'sessions': [{'id': 's1'}]}

    monkeypatch.setattr(mod.requests, 'request', lambda *a, **k: Resp())
    monkeypatch.setattr(mod, '_brokerHealth', lambda: {'sessions': 1})
    client = mod.app.test_client()
    headers = {internal_api.TOKEN_HEADER: 'front-token'}
    resp = client.get('/sessions', headers=headers)
    assert resp.status_code == 200
    assert resp.get_json()['sessions'][0]['id'] == 's1'
    health = client.get('/health').get_json()
    assert health['front'] is True
    assert health['brokerOk'] is True


def test_front_returns_503_without_broker(monkeypatch):
    mod = _load('sessiond', 'local', monkeypatch)
    monkeypatch.setattr(config, 'getSessiondToken', lambda kind: 'front-token')
    monkeypatch.setattr(mod, '_brokerBase', lambda: '')
    client = mod.app.test_client()
    resp = client.get('/sessions', headers={internal_api.TOKEN_HEADER: 'front-token'})
    assert resp.status_code == 503
    assert client.get('/health').get_json()['brokerOk'] is False
