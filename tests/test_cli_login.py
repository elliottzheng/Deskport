# -*- coding: utf-8 -*-
"""CLI 登录链接: 发起->主人确认->轮询换 token 用后即焚。"""
import json
import os

import pytest

import config
from modules import cli_login


@pytest.fixture
def env(tmp_path, monkeypatch):
    cli_login._resetForTests()          # start 按 IP 限速计数跨用例隔离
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


def _start(client, ip):
    return client.post('/api/agent/cli/login/start', json={'name': 'cli'},
                       environ_base={'REMOTE_ADDR': ip})


def test_cli_login_start_rate_limited_per_ip(env, monkeypatch):
    """无鉴权 start 按 IP 限速 (Gemini P0-2): 同 IP 超限 429, 他 IP 不受累。"""
    client, _ = env
    monkeypatch.setattr(cli_login, 'START_MAX_PER_IP', 3)
    monkeypatch.setattr(cli_login, 'START_MAX_PENDING_PER_IP', 99)
    for _ in range(3):
        assert _start(client, '10.0.0.1').status_code == 200
    assert _start(client, '10.0.0.1').status_code == 429
    assert _start(client, '10.0.0.2').status_code == 200


def test_cli_login_start_pending_cap_per_ip(env, monkeypatch):
    """单 IP 待确认上限: 防刷满全局槽位 DoS 他人登录。"""
    client, _ = env
    monkeypatch.setattr(cli_login, 'START_MAX_PER_IP', 99)
    monkeypatch.setattr(cli_login, 'START_MAX_PENDING_PER_IP', 2)
    assert _start(client, '10.0.0.3').status_code == 200
    assert _start(client, '10.0.0.3').status_code == 200
    assert _start(client, '10.0.0.3').status_code == 429
    assert _start(client, '10.0.0.4').status_code == 200


def test_cli_login_save_without_fchmod(env, monkeypatch):
    """Windows 无 os.fchmod (Gemini P0-2): _save 平台守卫后照常落盘。"""
    monkeypatch.delattr(os, 'fchmod', raising=False)
    cli_login._save({'probe': {'status': 'pending'}})
    with open(cli_login._path(), encoding='utf-8') as f:
        assert json.load(f)['probe']['status'] == 'pending'


def test_full_token_approves_cli_login_and_no_self_approve(env):
    client, tokens = env
    from modules.agent_api import tokenHash
    tokens.append({'id': 'approver1', 'name': 'muse', 'tokenHash': tokenHash('dk_full')})
    tokens.append({'id': 'limited1', 'name': 'lim', 'tokenHash': tokenHash('dk_lim'),
                   'scopes': ['upload']})
    code = client.post('/api/agent/cli/login/start',
                       json={'name': 'doubao'}).get_json()['code']
    # 非全权不能批
    assert client.post('/api/agent/cli/login/confirm', json={'code': code},
                       headers={'X-Agent-Token': 'dk_lim'}).status_code == 401
    # 全权 CLI 可批另一个 CLI
    assert client.post('/api/agent/cli/login/confirm', json={'code': code},
                       headers={'X-Agent-Token': 'dk_full'}).status_code == 200
    got = client.post('/api/agent/cli/login/poll', json={'code': code}).get_json()
    assert got['status'] == 'confirmed'
    # 自批拒绝: 申请时带同一 token, 再用它批
    code2 = client.post('/api/agent/cli/login/start', json={'name': 'self'},
                        headers={'X-Agent-Token': 'dk_full'}).get_json()['code']
    assert client.post('/api/agent/cli/login/confirm', json={'code': code2},
                       headers={'X-Agent-Token': 'dk_full'}).status_code == 403
