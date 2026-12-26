# -*- coding: utf-8 -*-
"""CLI 登录链接: 发起->主人确认->轮询换 token 用后即焚。"""
import pytest

import config
from modules import cli_login


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = str(tmp_path / 'state')
    monkeypatch.setattr(config, 'stateDir', lambda: state)
    monkeypatch.setattr(config, 'statePath', lambda f: state + '/' + f)
    tokens = []
    monkeypatch.setattr(config, 'getAgentTokens', lambda: list(tokens))
    monkeypatch.setattr(config, 'setAgentTokens',
                        lambda rows: tokens.__setitem__(slice(None), rows))
    from app import create_app
    app, _ = create_app()
    app.config.update(TESTING=True)
    return app.test_client(), tokens


def test_cli_login_flow(env):
    client, tokens = env
    r = client.post('/api/agent/cli/login/start', json={'name': 'muse-cli'})
    assert r.status_code == 200
    code, short = r.get_json()['code'], r.get_json()['shortCode']
    assert len(short) == 4
    # 未确认轮询 pending; 未登录确认页 401
    assert client.post('/api/agent/cli/login/poll',
                       json={'code': code}).get_json()['status'] == 'pending'
    assert client.get('/cli/login?code=' + code).status_code == 401
    with client.session_transaction() as sess:
        sess['authenticated'] = True
    page = client.get('/cli/login?code=' + code)
    assert page.status_code == 200 and short.encode() in page.data
    assert client.post('/api/agent/cli/login/confirm',
                       data={'code': code}).status_code == 200
    got = client.post('/api/agent/cli/login/poll', json={'code': code}).get_json()
    assert got['status'] == 'confirmed' and got['token'].startswith('dk_')
    assert got['lead'] and got['instanceId']
    assert tokens and tokens[0]['lead'] == got['lead']
    # 用后即焚
    assert client.post('/api/agent/cli/login/poll',
                       json={'code': code}).status_code == 404
