# -*- coding: utf-8 -*-
"""CLI 登录链接: 发起->主人确认->轮询换 token 用后即焚。"""
import json
import os
import re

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
    monkeypatch.setattr(config, 'appendAgentToken',
                        lambda row: tokens.append(dict(row)) or row)
    def _replace(remove_ids, row):
        remove = {str(x) for x in remove_ids if str(x or '')}
        revoked = [str(t['id']) for t in tokens
                   if t.get('id') and str(t.get('id')) in remove]
        tokens[:] = [t for t in tokens
                     if not (t.get('id') and str(t.get('id')) in remove)]
        tokens.append(dict(row)); return revoked
    monkeypatch.setattr(config, 'replaceAgentTokens', _replace)
    from app import create_app
    app, _ = create_app()
    app.config.update(TESTING=True)
    return app.test_client(), tokens


def test_cli_login_flow(env):
    client, tokens = env
    r = client.post('/api/agent/cli/login/start', json={'name': 'muse-cli'})
    assert r.status_code == 200
    code, short = r.get_json()['code'], r.get_json()['shortCode']
    secret = r.get_json()['pollSecret']
    assert len(short) == 4
    # 未确认轮询 pending; 未登录确认页 401
    assert client.post('/api/agent/cli/login/poll',
                       json={'code': code, 'pollSecret': secret}
                       ).get_json()['status'] == 'pending'
    # 仅凭 code 不能截胡 (pollSecret 强校验)
    assert client.post('/api/agent/cli/login/poll',
                       json={'code': code}).status_code == 403
    assert client.get('/cli/login?code=' + code).status_code == 401
    with client.session_transaction() as sess:
        sess['authenticated'] = True
    page = client.get('/cli/login?code=' + code)
    assert page.status_code == 200 and short.encode() in page.data
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"',
                           page.data.decode()))
    assert client.post('/api/agent/cli/login/confirm',
                       data=form).status_code == 200
    # 明文 token 不落盘
    with open(cli_login._path(), encoding='utf-8') as f:
        assert 'dk_' not in f.read()
    got = client.post('/api/agent/cli/login/poll',
                      json={'code': code, 'pollSecret': secret}).get_json()
    assert got['status'] == 'confirmed' and got['token'].startswith('dk_')
    assert got['lead'] and got['instanceId']
    assert tokens and tokens[0]['lead'] == got['lead']
    # 用后即焚
    assert client.post('/api/agent/cli/login/poll',
                       json={'code': code, 'pollSecret': secret}
                       ).status_code == 404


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


def _start_full(client, name='doubao', headers=None):
    r = client.post('/api/agent/cli/login/start', json={'name': name},
                    headers=headers or {})
    assert r.status_code == 200
    return r.get_json()


def _confirm(client, start, token, short=None):
    return client.post('/api/agent/cli/login/confirm',
                       json={'code': start['code'],
                             'shortCode': short or start['shortCode']},
                       headers={'X-Agent-Token': token})


def test_full_token_approves_cli_login_and_no_self_approve(env):
    client, tokens = env
    from modules.agent_api import tokenHash
    tokens.append({'id': 'approver1', 'name': 'muse', 'lead': 'ld_root',
                   'tokenHash': tokenHash('dk_full')})
    tokens.append({'id': 'limited1', 'name': 'lim', 'tokenHash': tokenHash('dk_lim'),
                   'scopes': ['upload']})
    start = _start_full(client)
    # 非全权 403; 短码错 403
    assert _confirm(client, start, 'dk_lim').status_code == 403
    assert _confirm(client, start, 'dk_full', short='0000'
                    if start['shortCode'] != '0000' else '1111').status_code == 403
    # 全权 CLI 可批, JSON 响应 (CLI 不崩), 新 token 不可再批 (阻断繁殖)
    r = _confirm(client, start, 'dk_full')
    assert r.status_code == 200 and r.get_json()['ok'] is True
    got = client.post('/api/agent/cli/login/poll',
                      json={'code': start['code'],
                            'pollSecret': start['pollSecret']}).get_json()
    assert got['status'] == 'confirmed'
    issued = [t for t in tokens if t['id'] == r.get_json()['issuedTokenId']][0]
    assert issued['scopes'] == ['full']
    assert issued['canApproveCliLogin'] is False
    start2 = _start_full(client, 'grandchild')
    assert _confirm(client, start2, got['token']).status_code == 403
    # 自批: 同 token / 同 lead 换 token 均拒
    start3 = _start_full(client, 'self', {'X-Agent-Token': 'dk_full'})
    assert _confirm(client, start3, 'dk_full').status_code == 403
    tokens.append({'id': 'approver2', 'name': 'muse2', 'lead': 'ld_root',
                   'tokenHash': tokenHash('dk_full2')})
    assert _confirm(client, start3, 'dk_full2').status_code == 403


def test_federation_device_ticket_cannot_approve(env, monkeypatch):
    client, tokens = env
    from modules.agent_api import tokenHash
    monkeypatch.setattr(config, 'getFederationToken', lambda: 'fed-secret')
    tokens.append({'id': 'dev1', 'name': 'phone', 'kind': 'device',
                   'scopes': ['full'], 'tokenHash': tokenHash('dk_dev')})
    start = _start_full(client)
    assert _confirm(client, start, 'fed-secret').status_code == 403
    assert _confirm(client, start, 'dk_dev').status_code == 403
    r = client.post('/api/agent/cli/login/confirm',
                    json={'code': start['code'], 'shortCode': start['shortCode']},
                    headers={'X-Deskport-Token': 'fed-secret'})
    assert r.status_code == 403
    r = client.post('/api/agent/cli/login/confirm',
                    json={'code': start['code'], 'shortCode': start['shortCode']},
                    headers={'X-Deskport-Ticket': 'x.y'})
    assert r.status_code == 403


def test_scope_inheritance_strict_and_deep_copy(env):
    client, tokens = env
    from modules.agent_api import tokenHash
    caps = [{'action': '*', 'resource': '*'}]
    tokens.append({'id': 'root', 'name': 'root', 'scopes': ['full'],
                   'capabilities': caps, 'onBehalfOf': 'zheng',
                   'tokenHash': tokenHash('dk_root')})
    start = _start_full(client)
    r = _confirm(client, start, 'dk_root')
    assert r.status_code == 200
    issued = [t for t in tokens if t['id'] == r.get_json()['issuedTokenId']][0]
    assert issued['capabilities'] == caps
    assert issued['capabilities'] is not caps
    assert issued['onBehalfOf'] == 'zheng'
    # 畸形 scopes (字符串/空/未知) 一律 403 不回退全权
    for i, bad in enumerate(['full', [], ['bogus'], [123]]):
        tokens.append({'id': 'bad%d' % i, 'name': 'bad', 'scopes': bad,
                       'capabilities': caps,
                       'tokenHash': tokenHash('dk_bad%d' % i)})
        s = _start_full(client, 'x%d' % i)
        assert _confirm(client, s, 'dk_bad%d' % i).status_code == 403


def test_approve_quota(env, monkeypatch):
    client, tokens = env
    from modules.agent_api import tokenHash
    monkeypatch.setattr(cli_login, 'APPROVE_MAX_PER_TOKEN', 1)
    tokens.append({'id': 'root', 'name': 'root',
                   'tokenHash': tokenHash('dk_root')})
    assert _confirm(client, _start_full(client, 'a'), 'dk_root').status_code == 200
    assert _confirm(client, _start_full(client, 'b'), 'dk_root').status_code == 429


def test_rebind_existing_lead(env):
    client, tokens = env
    from modules.agent_api import tokenHash
    tokens.append({'id': 'approver1', 'name': 'muse', 'lead': 'ld_root',
                   'tokenHash': tokenHash('dk_full')})
    r = _confirm(client, _start_full(client, 'Dot'), 'dk_full')
    assert r.status_code == 200
    lead_id = r.get_json()['lead']
    # 同名再申请: 不加 rebind 报同名, 加 rebind 复用同一主管发新 token
    s2 = _start_full(client, 'Dot')
    assert _confirm(client, s2, 'dk_full').status_code == 400
    r2 = client.post('/api/agent/cli/login/confirm',
                     json={'code': s2['code'], 'shortCode': s2['shortCode'],
                           'rebind': True},
                     headers={'X-Agent-Token': 'dk_full'})
    assert r2.status_code == 200 and r2.get_json()['rebind'] is True
    assert r2.get_json()['lead'] == lead_id
    # 旧 token 已吊销, 只剩审批者+新 token
    assert r2.get_json()['revokedTokenIds']
    assert len([t for t in tokens if t.get('lead') == lead_id]) == 1


def test_rebind_keeps_same_name_leadless_token(env):
    """P1-新-1: 同名但 lead 为空的令牌 (含无主管根令牌) 不得被悬空清理误吊销。"""
    client, tokens = env
    from modules.agent_api import tokenHash
    tokens.append({'id': 'approver1', 'name': 'muse', 'lead': 'ld_root',
                   'tokenHash': tokenHash('dk_full')})
    tokens.append({'id': 'leadless', 'name': 'Dot', 'lead': '',
                   'tokenHash': tokenHash('dk_leadless')})
    tokens.append({'name': 'Dot', 'lead': 'ld_ghost',
                   'tokenHash': tokenHash('dk_noid')})   # 无 id 悬空
    assert _confirm(client, _start_full(client, 'Dot'), 'dk_full').status_code == 200
    s2 = _start_full(client, 'Dot')
    r2 = client.post('/api/agent/cli/login/confirm',
                     json={'code': s2['code'], 'shortCode': s2['shortCode'],
                           'rebind': True},
                     headers={'X-Agent-Token': 'dk_full'})
    assert r2.status_code == 200
    assert 'leadless' not in r2.get_json()['revokedTokenIds']
    assert any(t.get('id') == 'leadless' for t in tokens)


def test_replace_agent_tokens_empty_id_not_removed(monkeypatch):
    """config.replaceAgentTokens: 空/None ID 不得误删无 id 令牌。"""
    store = {'agentTokens': [{'name': 'noid'}, {'id': '', 'name': 'empty'},
                             {'id': 'x', 'name': 'x'}]}
    monkeypatch.setattr(config, 'load', lambda: store)
    monkeypatch.setattr(config, '_save', lambda cfg: None)
    revoked = config.replaceAgentTokens([None, '', 'x'], {'id': 'new'})
    assert revoked == ['x']
    assert [t.get('name') for t in store['agentTokens']] == ['noid', 'empty', None]


def test_rebind_guards(env):
    client, tokens = env
    from modules.agent_api import tokenHash
    tokens.append({'id': 'approver1', 'name': 'muse', 'lead': 'ld_root',
                   'tokenHash': tokenHash('dk_full')})
    assert _confirm(client, _start_full(client, 'Dot'), 'dk_full').status_code == 200
    # rebind 找不到目标 404 不静默新建; "false" 不误触发; 默认名拒重绑
    s3 = _start_full(client, 'Nope')
    assert client.post('/api/agent/cli/login/confirm',
                       json={'code': s3['code'], 'shortCode': s3['shortCode'],
                             'rebind': True},
                       headers={'X-Agent-Token': 'dk_full'}).status_code == 404
    s4 = _start_full(client, 'Dot')
    assert client.post('/api/agent/cli/login/confirm',
                       json={'code': s4['code'], 'shortCode': s4['shortCode'],
                             'rebind': 'false'},
                       headers={'X-Agent-Token': 'dk_full'}).status_code == 400
    s5 = _start_full(client, 'cli-agent')
    assert client.post('/api/agent/cli/login/confirm',
                       json={'code': s5['code'], 'shortCode': s5['shortCode'],
                             'rebind': True},
                       headers={'X-Agent-Token': 'dk_full'}).status_code == 403
    # 绑自身主管拒
    s6 = _start_full(client, 'muse')
    assert client.post('/api/agent/cli/login/confirm',
                       json={'code': s6['code'], 'shortCode': s6['shortCode'],
                             'rebind': True},
                       headers={'X-Agent-Token': 'dk_full'}).status_code in (403, 404)
