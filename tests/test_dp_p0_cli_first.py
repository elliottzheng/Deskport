# -*- coding: utf-8 -*-
"""DP 精简 P0 小批（CLI-First）2026-12-28：webhook/longpoll 实测缺陷回归。

实测缺陷：①inbox/wait 非数字/负数 since 静默当 0 全量重放；
②since>lastSeq 游标永久卡死；③截头窗口外 gap 静默丢事件；
④单批无 limit 上限；⑤webhook :0 端口与 NAT64 嵌内网地址放行；
⑥webhook test event_id 恒 <lead>:0 被去重消费方丢弃；
⑦熔断/队列满丢弃只进 log 不进审计。
"""
import json
import time

import pytest

import config as configMod
from modules import events as eventsMod, lead_webhook, leads_inbox

PASSWORD = 'pw-p0-test-123'


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfgfile = tmp_path / 'config.json'
    cfgfile.write_text(json.dumps({'password': PASSWORD}), encoding='utf-8')

    def statePathInTmp(filename):
        target = tmp_path / 'state' / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        return str(target)
    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfgfile))
    monkeypatch.setattr(configMod, 'statePath', statePathInTmp)
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    configMod._cache.update(mtime=None, data=None)
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    client = app.test_client()
    assert client.post('/login', data={'password': PASSWORD}).status_code == 302
    resp = client.post('/api/settings/agent-tokens',
                       data=json.dumps({'name': 'p0'}),
                       content_type='application/json')
    tok = resp.get_json()['token']
    lead = app.test_client().post(
        '/api/agent/lead', data=json.dumps({'name': 'p0主管'}),
        content_type='application/json',
        headers={'X-Agent-Token': tok}).get_json()['lead']
    return {'app': app, 'tok': tok, 'lead': lead}


def _get(env, path):
    return env['app'].test_client().get(
        path, headers={'X-Agent-Token': env['tok']})


def test_wait_strict_params(env):
    leads_inbox.append(env['lead']['id'], 'up', 'notice', 'x')
    for q in ('since=abc', 'since=-1', 'timeout=abc', 'timeout=-3',
              'limit=0', 'limit=501', 'limit=abc'):
        resp = _get(env, '/api/agent/leads/inbox/wait?%s&timeout=0' % q
                    if 'timeout' not in q else
                    '/api/agent/leads/inbox/wait?since=0&%s' % q)
        assert resp.status_code == 400, (q, resp.get_json())
        assert resp.get_json()['code'] == 'invalid_argument'


def test_wait_cursor_ahead_resets(env):
    seq = leads_inbox.append(env['lead']['id'], 'up', 'notice', 'x')
    started = time.time()
    body = _get(env, '/api/agent/leads/inbox/wait?since=999&timeout=30'
                ).get_json()
    assert time.time() - started < 5          # 不白等满 timeout
    assert body['cursorReset'] is True and body['cursor'] == seq
    assert body['timedOut'] is False


def test_wait_limit_and_has_more(env):
    for i in range(5):
        leads_inbox.append(env['lead']['id'], 'up', 'notice', 'm%d' % i)
    body = _get(env, '/api/agent/leads/inbox/wait?since=0&timeout=0&limit=2'
                ).get_json()
    assert len(body['events']) == 2 and body['hasMore'] is True
    assert body['gap'] is False
    nxt = _get(env, '/api/agent/leads/inbox/wait?since=%d&timeout=0&limit=2'
               % body['cursor']).get_json()
    assert [e['seq'] for e in nxt['events']] == [3, 4]


def test_wait_gap_after_trim(env):
    for _ in range(leads_inbox.MAX_ENTRIES + 10):
        leads_inbox.append(env['lead']['id'], 'up', 'notice', 'x')
    body = _get(env, '/api/agent/leads/inbox/wait?since=1&timeout=0'
                ).get_json()
    assert body['gap'] is True and body['oldestSeq'] > 2
    fresh = _get(env, '/api/agent/leads/inbox/wait?since=%d&timeout=0'
                 % (body['oldestSeq'] - 1)).get_json()
    assert fresh['gap'] is False


def test_webhook_url_port0_and_embedded_ip():
    for bad in ('https://example.com:0/hook',
                'https://[64:ff9b::a9fe:a9fe]/hook',
                'https://[64:ff9b:1::1]/hook',
                'https://[2002:7f00:1::]/hook'):
        _p, err = lead_webhook.validateUrl(bad)
        assert err, bad
    _p, err = lead_webhook.validateUrl('https://example.com/hook')
    assert not err


def test_webhook_test_event_id_unique():
    bodies = []
    hook = {'url': 'https://example.com/hook', 'secret': 's' * 20,
            'kinds': [], 'includeText': False}
    for _ in range(2):
        ok, _d = lead_webhook.deliver(
            'leadX', {'seq': 0, 'kind': 'webhook_test', 'at': 1.0},
            hook=hook, test=True,
            _post=lambda p, i, b, h: bodies.append(json.loads(b)) or 200)
        assert ok
    assert bodies[0]['event_id'] != bodies[1]['event_id']
    assert bodies[0]['event_id'].startswith('leadX:test:')


def test_webhook_drop_audited(env, monkeypatch):
    logged = []
    monkeypatch.setattr(eventsMod, 'log',
                        lambda *a, **k: logged.append(a))
    leadId = env['lead']['id']
    with lead_webhook._LOCK:
        data = lead_webhook._load()
        data[leadId] = {'url': 'https://example.com/hook',
                        'secret': 's' * 20, 'kinds': [],
                        'includeText': False}
        lead_webhook._save(data)
    lead_webhook._CIRCUIT[leadId] = (9, time.time() + 300)
    try:
        lead_webhook.dispatch(leadId, {'seq': 42, 'kind': 'peer'})
    finally:
        lead_webhook._CIRCUIT.pop(leadId, None)
    assert any(a[0] == 'lead.webhook.drop' and 'circuit-open' in str(a)
               for a in logged)


def test_webhook_workers_daemon():
    lead_webhook._ensureWorkers()
    assert lead_webhook._WORKERS
    assert all(t.daemon for t in lead_webhook._WORKERS)


def test_wait_gap_all_down_no_long_wait(env):
    for _ in range(leads_inbox.MAX_ENTRIES + 10):
        leads_inbox.append(env['lead']['id'], 'down', 'notice', 'x')
    started = time.time()
    body = _get(env, '/api/agent/leads/inbox/wait?since=1&timeout=30').get_json()
    assert time.time() - started < 5
    assert body['gap'] is True and body['events'] == []
    assert body['cursor'] == body['lastSeq'] and body['timedOut'] is False


def test_dispatch_semaphore_released_on_enqueue_error(env, monkeypatch):
    leadId = env['lead']['id']
    with lead_webhook._LOCK:
        data = lead_webhook._load()
        data[leadId] = {'url': 'https://example.com/hook', 'secret': 's' * 20,
                        'kinds': [], 'includeText': False}
        lead_webhook._save(data)
    monkeypatch.setattr(lead_webhook, '_ensureWorkers',
                        lambda: (_ for _ in ()).throw(RuntimeError('boom')))
    before = lead_webhook._PENDING._value
    lead_webhook.dispatch(leadId, {'seq': 1, 'kind': 'peer'})
    assert lead_webhook._PENDING._value == before


def test_webhook_queue_full_audited(env, monkeypatch):
    logged = []
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: logged.append(a))
    leadId = env['lead']['id']
    with lead_webhook._LOCK:
        data = lead_webhook._load()
        data[leadId] = {'url': 'https://example.com/hook', 'secret': 's' * 20,
                        'kinds': [], 'includeText': False}
        lead_webhook._save(data)
    monkeypatch.setattr(lead_webhook._PENDING, 'acquire', lambda **k: False)
    lead_webhook.dispatch(leadId, {'seq': 7, 'kind': 'peer'})
    assert any(a[0] == 'lead.webhook.drop' and 'queue-full' in str(a)
               for a in logged)


def test_resolve_public_embedded_ipv6(monkeypatch):
    import socket as socketMod
    for ip in ('2001:0:7f00:1::1', '64:ff9b::a9fe:a9fe',
               '::ffff:0:7f00:1', '::7f00:1'):
        monkeypatch.setattr(socketMod, 'getaddrinfo',
                            lambda *a, _ip=ip, **k: [(None, None, None, None, (_ip, 443))])
        with pytest.raises(ValueError):
            lead_webhook._resolvePublic('example.com')


def test_cli_inbox_wait_limit_gap_streams(monkeypatch, capsys):
    import argparse, importlib.util, os, sys
    sdk = os.path.join(os.path.dirname(__file__), '..', 'sdk')
    sys.path.insert(0, os.path.abspath(sdk))
    spec = importlib.util.spec_from_file_location(
        'dp_cli_p0', os.path.join(sdk, 'deskport_cli.py'))
    cli = importlib.util.module_from_spec(spec); spec.loader.exec_module(cli)
    seen = {}
    def fake_call(base, path, token, timeout=None):
        seen['path'] = path
        return {'gap': True, 'oldestSeq': 99, 'events': [], 'cursor': 120}
    monkeypatch.setattr(cli, 'call', fake_call)
    args = argparse.Namespace(cmd='inbox-wait', since=1, timeout=0, limit=7, json=True)
    cli._job_cmd(args, 'http://x', 'tok')
    out, err = capsys.readouterr()
    assert 'limit=7' in seen['path'] and '警告' in err and '警告' not in out
    assert json.loads(out).get('gap', json.loads(out).get('data',{}).get('gap')) is True
