# -*- coding: utf-8 -*-
"""Gemini 二次复审第二优先级: WS 观测闭环/机群页/下载令牌重试/
Linux-macOS 自重启/反代真实 IP 限速。"""
import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

import config
from modules import fleet, tasks_federation
from modules.federation import (download as fed_download,
                                node_health as federation_node_health,
                                report as federation_report)
from modules.federation import crypto as fc
from modules.federation.client import FederationClient
from modules.federation.ws import hello_signed_bytes, load_identity

SUMMARY = {'build': 'b-ws-9', 'host': 'xmu-pc', 'runningTasks': 2,
           'disk': {'freeBytes': 10, 'totalBytes': 100},
           'services': [{'kind': 'web', 'ok': True, 'pid': 7}]}
NODES = [{'name': 'local', 'kind': 'local', 'models': ['m1'],
          'defaultModel': 'm1', 'os': 'linux', 'shells': ['bash'],
          'cwdRoots': ['/srv'], 'online': True},
         {'name': 'codexmu', 'kind': 'agent', 'models': ['m2'],
          'defaultModel': 'm2', 'os': 'linux', 'shells': ['bash'],
          'cwdRoots': ['/srv/app'], 'defaultCwd': '/srv/app'}]


def provider(scope=None):
    return {'summary': dict(SUMMARY), 'nodes': [dict(n) for n in NODES],
            'reportedAt': int(time.time())}


# ---------------------------------------------------------- 1) WS 观测闭环
def test_hello_carries_summary_nodes_signed_and_hub_caches(tmp_path,
                                                           monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    client = FederationClient('http://hub:6789', 'm1', 'M1',
                              report_provider=provider)
    frame = client.hello_frame('chal-1')
    payload = frame['payload']
    assert payload['report']['summary']['build'] == 'b-ws-9'
    assert [n['name'] for n in payload['report']['nodes']] == \
        ['local', 'codexmu']
    # 签名覆盖 report (含 summary/nodes): 篡改即验签失败
    ident = load_identity()
    sig = fc.b64u_decode(payload['signature'])
    public = fc.b64u_decode(ident['public'])
    assert fc.verify(public, hello_signed_bytes(payload), sig)
    payload['report']['summary']['build'] = 'evil'
    assert not fc.verify(public, hello_signed_bytes(payload), sig)
    payload['report']['summary']['build'] = 'b-ws-9'

    from modules.federation.ws import HubRegistry
    from modules.federation.queue import OfflineQueue
    queue = OfflineQueue(str(tmp_path / 'q.json'))
    reg = HubRegistry(lambda mid: public if mid == 'm1' else None,
                      queue=queue)
    payload['challenge'] = reg.issue_challenge()
    payload['signature'] = fc.b64u(fc.sign(
        fc.b64u_decode(ident['seed']), hello_signed_bytes(payload)))
    conn, why = reg.handle_hello(frame, lambda f: None)
    assert conn is not None, why
    rows = federation_report.ws_status_rows(reg.connections.values())
    assert rows[0]['summary']['build'] == 'b-ws-9'
    assert rows[0]['summary']['runningTasks'] == 2
    assert [n['name'] for n in rows[0]['nodes']] == ['local', 'codexmu']
    # 周期帧刷新缓存
    newer = provider()
    newer['summary'] = dict(SUMMARY, build='b-ws-10', runningTasks=5)
    newer['reportedAt'] += 10
    reg.handle_frame(conn, {'type': 'nodes.report', 'payload': newer})
    rows = federation_report.ws_status_rows(reg.connections.values())
    assert rows[0]['summary']['build'] == 'b-ws-10'
    assert rows[0]['summary']['runningTasks'] == 5


def test_client_periodic_nodes_report_frame():
    sent = []

    class FakeWs:
        def send(self, text):
            sent.append(json.loads(text))

        def close(self):
            pass

    client = FederationClient('http://hub:6789', 'm1', 'M1',
                              report_provider=provider,
                              pinned_public=load_identity()['public'])
    client.heartbeat_sec = 0.01
    client.report_every = 2
    client.pong_timeout_sec = 60
    ws = FakeWs()
    client._ws = ws
    thread = threading.Thread(target=client._heartbeat, args=(ws,),
                              daemon=True)
    thread.start()
    deadline = time.time() + 3
    while time.time() < deadline and not any(
            f['type'] == 'nodes.report' for f in sent):
        time.sleep(0.01)
    client.stop()
    reports = [f for f in sent if f['type'] == 'nodes.report']
    assert reports and reports[0]['payload']['summary']['build'] == 'b-ws-9'
    assert any(f['type'] == 'ping' for f in sent)


def test_report_cleaning_caps_and_drops_forged_kinds():
    raw = {'summary': dict(SUMMARY, token='secret', path='/etc/passwd'),
           'nodes': NODES + [{'name': 'fake', 'kind': 'federation'},
                             {'name': 'x' * 200, 'kind': 'agent'}] * 100,
           'reportedAt': 123}
    cleaned = federation_report.clean_report(raw)
    assert 'token' not in cleaned['summary']
    assert 'path' not in cleaned['summary']
    assert all(n['kind'] in ('local', 'agent') for n in cleaned['nodes'])
    assert len(cleaned['nodes']) <= federation_report.MAX_NODES
    assert federation_report.clean_report(None) == \
        {'summary': {}, 'nodes': [], 'reportedAt': 0}
    # tasks 能力关掉不报执行点
    report = federation_report.collect_report(
        {'capabilities': {'tasks': 'none'}})
    assert report['nodes'] == []


def _fake_conn(report=None, last_seen=None):
    return SimpleNamespace(member_id='ws1', name='WS1', scope={},
                           closed=False, last_seen=last_seen or time.time(),
                           report=report or {})


def test_member_call_ws_uses_cache_then_channel_never_http(monkeypatch):
    conn = _fake_conn({'hello': dict(provider(), health='ok')})
    calls = []

    class Reg:
        connections = {'ws1': conn}

        def call(self, mid, ftype, payload, actor, capability=None,
                 need='read', timeout=30):
            calls.append((mid, ftype, payload, need, timeout))
            return {'status': 200, 'body': {'ok': True, 'models': ['m1']}}

    monkeypatch.setattr('modules.federation.ws_hub.registry', lambda: Reg())

    def boom(*a, **k):
        raise AssertionError('WS 成员不应走 HTTP')

    member = {'id': 'ws1', 'name': 'WS1', 'transport': 'ws', 'base': ''}
    status, listing = federation_node_health.memberCall(
        member, 'GET', '/api/tasks/nodes', timeout=4, http_call=boom)
    assert status == 200
    assert [n['name'] for n in listing['nodes']] == ['local', 'codexmu']
    assert calls == []      # 列表命中缓存, 无通道往返
    # 健康现查走 task.call 通道
    status, data = federation_node_health.fetchLocalHealth(
        member, lambda m, method, path, payload=None, timeout=20:
        federation_node_health.memberCall(m, method, path, payload,
                                          timeout, http_call=boom))
    assert status == 200 and data['ok'] is True and data['kind'] == 'federation'
    assert calls[0][1] == 'task.call'
    assert calls[0][2]['path'] == '/api/tasks/nodes/local/health'
    # 旧成员未上报: 列表回落通道现查, 仍不走 HTTP
    conn.report = {}
    status, data = federation_node_health.memberCall(
        member, 'GET', '/api/tasks/nodes', timeout=4, http_call=boom)
    assert status == 200 and calls[-1][2]['path'] == '/api/tasks/nodes'
    # tasks_federation._memberCall 同口径分发
    monkeypatch.setattr(tasks_federation, '_httpMemberCall', boom)
    status, _ = tasks_federation._memberCall(member, 'GET', '/api/tasks/nodes')
    assert status == 200


# ---------------------------------------------------------- 2) 机群页
def _remote(mid, name, transport, files=False):
    return {'id': mid, 'name': name, 'base': 'http://x:1' if transport == 'pull' else '',
            'token': 't', 'transport': transport, 'files': files}


def test_fleet_ws_summary_and_same_name_ws_not_merged(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [
        _remote('ws-a', 'XMU', 'ws'), _remote('ws-b', 'XMU', 'ws'),
        _remote('pull-1', 'XMU', 'pull', files=True),
        _remote('pull-2', 'i7', 'pull', files=False)])
    monkeypatch.setattr(fleet, '_probe',
                        lambda r: (True, {'build': 'bp'}, '', 1))
    now = int(time.time())
    monkeypatch.setattr(fleet, '_wsStatus', lambda: {
        'ws-a': {'id': 'ws-a', 'online': True, 'lastSeen': now, 'scope': {},
                 'summary': dict(SUMMARY)},
        'ws-b': {'id': 'ws-b', 'online': True, 'lastSeen': now, 'scope': {},
                 'summary': dict(SUMMARY, build='b-other')}})
    rows = {m['id']: m for m in fleet.machines()['machines'] if m['id']}
    assert set(rows) == {'ws-a', 'ws-b', 'pull-1', 'pull-2'}  # 不误合并/不吞
    assert rows['ws-a']['summary']['build'] == 'b-ws-9'
    assert rows['ws-a']['summary']['runningTasks'] == 2
    assert rows['ws-b']['summary']['build'] == 'b-other'
    assert rows['ws-a']['files'] is False and rows['pull-1']['files'] is True
    assert 'legacy' not in rows['ws-a']


def test_fleet_js_browse_files_gate():
    node = __import__('shutil').which('node')
    if not node:
        pytest.skip('无 node')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = r'''
const fs = require('fs');
let methods;
global.Vue = { createApp: opts => { methods = opts.methods;
                                   return { mount() {} }; } };
eval(fs.readFileSync(process.argv[1], 'utf8'));
const cases = [
  {transport: 'ws', files: true}, {transport: 'ws', files: false},
  {transport: 'pull', files: false}, {transport: 'pull', files: true},
  {transport: 'local', files: true}, {}];
console.log(JSON.stringify(cases.map(c => methods.canBrowseFiles(c))));
'''
    out = subprocess.run(
        [node, '-e', script,
         os.path.join(root, 'frontend', 'assets', 'js', 'fleet.js')],
        capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [False, False, False, True, True, False]
    html = open(os.path.join(root, 'frontend', 'fleet.html'),
                encoding='utf-8').read()
    assert 'v-if="canBrowseFiles(m)"' in html


# ---------------------------------------------------------- 3) 下载令牌重试
def test_download_token_grace_uses_expiry_and_member_binding(tmp_path):
    bundle = tmp_path / 'bundle.zip'
    bundle.write_bytes(b'zip')
    now = 1000.0
    token = fed_download.issue('ws1', str(bundle), now=now)
    assert fed_download.redeem(token, 'other', now=now + 1) == ''
    assert fed_download.redeem(token, 'ws1', now=now + 1) == str(bundle)
    assert fed_download.redeem(token, 'ws1', now=now + 30) == str(bundle)
    assert fed_download.redeem(token, '', now=now + 60) == str(bundle)
    # 次数封顶
    assert fed_download.redeem(token, 'ws1', now=now + 61) == ''
    # 宽限期后拒 (未超次数也拒)
    token2 = fed_download.issue('ws1', str(bundle), now=now)
    assert fed_download.redeem(token2, 'ws1', now=now)
    assert fed_download.redeem(
        token2, 'ws1', now=now + fed_download.GRACE_SEC + 1) == ''
    # 原过期硬上限: 宽限不外延
    token3 = fed_download.issue('ws1', str(bundle), ttl=10, now=now)
    assert fed_download.redeem(token3, 'ws1', now=now + 9)
    assert fed_download.redeem(token3, 'ws1', now=now + 11) == ''
    # 从未兑换也过期
    token4 = fed_download.issue('ws1', str(bundle), ttl=10, now=now)
    assert fed_download.redeem(token4, 'ws1', now=now + 11) == ''


def test_bundle_download_endpoint_allows_short_retry(tmp_path):
    from flask import Flask
    from modules.federation import update as fed_update
    bundle = tmp_path / 'bundle.zip'
    bundle.write_bytes(b'zip-bytes')
    app = Flask(__name__)
    app.register_blueprint(fed_update.blueprint)
    token = fed_download.issue('ws1', str(bundle))
    client = app.test_client()
    headers = {'X-Deskport-Download-Token': token, 'X-Deskport-Member': 'ws1'}
    for _ in range(fed_download.MAX_USES):
        resp = client.get('/api/federation/update/bundle', headers=headers)
        assert resp.status_code == 200 and resp.data == b'zip-bytes'
    assert client.get('/api/federation/update/bundle',
                      headers=headers).status_code == 403
    fed_download.revoke(token)


def test_fetch_bundle_retries_transient_but_not_403(tmp_path, monkeypatch):
    import hashlib
    payload = b'bundle-content'
    sha = hashlib.sha256(payload).hexdigest()
    attempts = []

    class Resp:
        def __init__(self, code):
            self.status_code = code

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def iter_content(self, n):
            yield payload

    def flaky(url, **kw):
        attempts.append(kw['headers'].get('X-Deskport-Member'))
        if len(attempts) == 1:
            raise fed_download.requests.ConnectionError('断流')
        return Resp(200)

    monkeypatch.setattr(fed_download.requests, 'get', flaky)
    dest = str(tmp_path / 'incoming.zip')
    ok, code, _ = fed_download.fetch_bundle(
        'http://hub/bundle', 'tok', dest, 10 * 1024 * 1024,
        member_id='ws1', sha256=sha, sleep=lambda s: None)
    assert ok and code == 200 and attempts == ['ws1', 'ws1']
    assert open(dest, 'rb').read() == payload

    attempts.clear()
    monkeypatch.setattr(fed_download.requests, 'get',
                        lambda url, **kw: attempts.append(1) or Resp(403))
    ok, code, _ = fed_download.fetch_bundle(
        'http://hub/bundle', 'bad', dest, 1024, sleep=lambda s: None)
    assert not ok and code == 403 and len(attempts) == 1


