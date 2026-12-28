# -*- coding: utf-8 -*-
"""外部主管 webhook：URL/SSRF 校验、HMAC 签名、重试、kind 过滤。"""
import hashlib
import hmac
import json

import pytest

import config as configMod
from modules import events as eventsMod, lead_webhook


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'statePath',
                        lambda f: str(tmp_path / f))
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    return tmp_path


def test_validate_url_rejects_ssrf():
    for bad in ('http://example.com/hook', 'https://127.0.0.1/hook',
                'https://10.0.0.1/hook', 'https://[::1]/hook',
                'https://localhost/hook', 'https://a.local/hook',
                'https://user:pw@example.com/hook',
                'https://example.com:8443/hook',
                'https://example.com/hook#frag'):
        _p, err = lead_webhook.validateUrl(bad)
        assert err, bad
    p, err = lead_webhook.validateUrl('https://example.com/hook?x=1')
    assert not err and p.hostname == 'example.com'


def test_resolve_rejects_private(monkeypatch):
    monkeypatch.setattr(lead_webhook.socket, 'getaddrinfo',
                        lambda *a, **k: [(2, 1, 6, '', ('192.168.1.5', 443))])
    with pytest.raises(ValueError):
        lead_webhook._resolvePublic('evil.example.com')


def test_sign_hmac():
    body = b'{"seq":1}'
    sig = lead_webhook.sign('s3cret', body, ts=123)
    expect = hmac.new(b's3cret', b'123.' + body, hashlib.sha256).hexdigest()
    assert sig == 't=123,v1=' + expect


def test_deliver_retry_and_signature(env):
    calls = []

    def post(parsed, ip, body, headers):
        calls.append((body, headers))
        return 500 if len(calls) < 3 else 200

    hook = {'url': 'https://example.com/hook', 'secret': 'x' * 16,
            'kinds': [], 'includeText': False}
    ok, _d = lead_webhook.deliver('ld_1', {'seq': 7, 'kind': 'peer',
                                           'at': 1, 'text': '秘密'},
                                  hook=hook, _post=post,
                                  _sleep=lambda s: None)
    assert ok and len(calls) == 3
    payload = json.loads(calls[0][0])
    assert payload['seq'] == 7 and 'text' not in payload
    assert calls[0][1]['X-Deskport-Signature'].startswith('t=')


def test_deliver_kind_filter_and_4xx_no_retry(env):
    hook = {'url': 'https://example.com/hook', 'secret': 'x' * 16,
            'kinds': ['peer']}
    ok, detail = lead_webhook.deliver('ld_1', {'seq': 1, 'kind': 'report'},
                                      hook=hook, _post=lambda *a: 200)
    assert not ok and detail == 'kind filtered'
    calls = []
    ok, _d = lead_webhook.deliver(
        'ld_1', {'seq': 2, 'kind': 'peer'}, hook=hook,
        _post=lambda *a: calls.append(1) or 404, _sleep=lambda s: None)
    assert not ok and len(calls) == 1
    # announce 系统公告不受 kinds 过滤（部署预告必须到达外部主管）
    ok, _d = lead_webhook.deliver(
        'ld_1', {'seq': 3, 'kind': 'announce'}, hook=hook,
        _post=lambda *a: 200, _sleep=lambda s: None)
    assert ok


def test_validate_url_neon_edges():
    for bad in ('https://example.com:99999/hook', 'https://example.com:abc/hook',
                'https://224.0.0.1/hook', 'https://localhost./hook',
                'https://a.local./hook', 'https://example.com/ho\r\nok',
                'https://[::ffff:127.0.0.1]/hook'):
        _p, err = lead_webhook.validateUrl(bad)
        assert err, bad


def _client(env, monkeypatch, agent, lead):
    from flask import Flask
    from modules import agent_api, leads_store
    monkeypatch.setattr(agent_api, 'agentFromRequest', lambda: agent)
    monkeypatch.setattr(leads_store, 'get', lambda lid: lead)
    monkeypatch.setattr(lead_webhook, '_resolvePublic',
                        lambda host: ['93.184.216.34'])
    app = Flask(__name__)
    app.register_blueprint(lead_webhook.blueprint)
    return app.test_client()


def test_endpoint_permission_gates(env, monkeypatch):
    lead = {'id': 'ld_1', 'status': 'active'}
    # 受限令牌 403
    c = _client(env, monkeypatch,
                {'name': 'up', 'kind': '', 'scopes': ['upload'],
                 'lead': 'ld_1'}, lead)
    assert c.post('/api/agent/leads/webhook',
                  json={'url': 'https://example.com/h',
                        'includeText': True}).status_code == 403
    # 联邦 kind 即使 full 也 403
    c = _client(env, monkeypatch,
                {'name': 'fed', 'kind': 'federation', 'scopes': ['full'],
                 'lead': 'ld_1'}, lead)
    assert c.get('/api/agent/leads/webhook').status_code == 403
    # paused 主管 403
    c = _client(env, monkeypatch,
                {'name': 'm', 'kind': '', 'scopes': ['full'], 'lead': 'ld_1'},
                {'id': 'ld_1', 'status': 'paused'})
    assert c.post('/api/agent/leads/webhook',
                  json={'url': 'https://example.com/h'}).status_code == 403


def test_endpoint_register_get_test_bypasses_kinds(env, monkeypatch):
    lead = {'id': 'ld_1', 'status': 'active'}
    c = _client(env, monkeypatch,
                {'name': 'm', 'kind': 'agent', 'scopes': ['full'],
                 'lead': 'ld_1'}, lead)
    r = c.post('/api/agent/leads/webhook',
               json={'url': 'https://example.com/h', 'kinds': ['peer'],
                     'secret': '                '})
    assert r.status_code == 400          # 16 空格弱 secret 拒
    r = c.post('/api/agent/leads/webhook',
               json={'url': 'https://example.com/h', 'kinds': ['peer']})
    assert r.status_code == 200 and r.get_json()['secret']
    got = c.get('/api/agent/leads/webhook').get_json()['webhook']
    assert 'secret' not in got and got['kinds'] == ['peer']
    monkeypatch.setattr(lead_webhook, '_postOnce', lambda *a: 200)
    r = c.post('/api/agent/leads/webhook/test')   # kinds=peer 也不挡 test
    assert r.status_code == 200 and r.get_json()['ok']
