# -*- coding: utf-8 -*-
"""真实 WS 环回端到端 (Gemini 第三批-1): 不 mock 传输层。

create_app() + flask_sock 经 werkzeug 真实 socket 监听 127.0.0.1 随机
端口, FederationClient 以 simple-websocket 真连: challenge -> 签名
hello -> welcome -> Hub registry.call 下发 exec.run/task.call ->
成员 handler 执行 -> result 帧回 Hub。另用原始 WS 客户端验坏签名
hello 被拒。仅身份注入是打桩 (同进程 Hub/成员不能共用 identity 文件),
传输、签名、帧编解码全走真路径。本机与 Windows CI 均可跑。
"""
import json
import threading
import time

import pytest
from werkzeug.serving import make_server

import config
from modules.federation import crypto as fc
from modules.federation import client as federation_client, ws as federation_ws, ws_hub as federation_ws_hub
from modules.federation.client import FederationClient

SCOPE = {'capabilities': {'tasks': 'write', 'exec': 'write'}}


@pytest.fixture()
def hub(monkeypatch):
    seed, public = fc.generate_keypair()
    member = {'id': 'm-loop', 'name': 'Loop', 'transport': 'ws',
              'base': '', 'token': '', 'publicKey': fc.b64u(public)}
    monkeypatch.setattr(config, 'getRemotes', lambda: [member])
    monkeypatch.setattr(federation_ws_hub, '_registry', None)
    hub_public = fc.b64u(federation_ws.hub_public())
    monkeypatch.setattr(federation_client, 'load_identity', lambda: {
        'seed': fc.b64u(seed), 'public': fc.b64u(public),
        'pinnedHubPublic': hub_public, 'memberId': 'm-loop'})
    from app import create_app
    app, _sock = create_app()
    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield 'http://127.0.0.1:%d' % server.server_port, seed
    federation_ws_hub.registry().disconnect('m-loop')
    server.shutdown()
    thread.join(timeout=5)
    federation_ws_hub._registry = None


def _wait_connected(timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        conn = federation_ws_hub.registry().connections.get('m-loop')
        if conn is not None and not conn.closed:
            return conn
        time.sleep(0.05)
    raise AssertionError('成员未在 %ss 内连上 Hub' % timeout)


def test_real_socket_hello_exec_and_task_call(hub):
    base, _seed = hub
    seen = []

    def exec_handler(payload, actor):
        seen.append(('exec', actor))
        return {'out': 'ran:' + payload['command'], 'exit': 0}

    def task_handler(payload, actor):
        seen.append(('task', actor))
        return {'status': 200, 'body': {'task': {'id': 't9'}}}

    client = FederationClient(
        base, 'm-loop', 'Loop', scope=SCOPE,
        handlers={'exec.run': exec_handler, 'task.call': task_handler},
        report_provider=lambda scope: {})
    client.heartbeat_sec = 1
    thread = threading.Thread(target=client.run_forever, daemon=True)
    thread.start()
    try:
        conn = _wait_connected()
        assert conn.name == 'Loop'
        reg = federation_ws_hub.registry()
        out = reg.call('m-loop', 'exec.run', {'command': 'echo hi'},
                       'lead:1', capability='exec', need='write', timeout=10)
        assert out == {'out': 'ran:echo hi', 'exit': 0}
        out = reg.call('m-loop', 'task.call',
                       {'method': 'GET', 'path': '/api/tasks/t9'},
                       'hub-owner', capability='tasks', need='read',
                       timeout=10)
        assert out == {'status': 200, 'body': {'task': {'id': 't9'}}}
        assert seen == [('exec', 'lead:1'), ('task', 'hub-owner')]
        # 心跳 ping/pong 真往返: last_seen 随 pong 前的 ping 帧刷新
        before = conn.last_seen
        deadline = time.time() + 5
        while conn.last_seen <= before and time.time() < deadline:
            time.sleep(0.05)
        assert conn.last_seen > before
    finally:
        client.stop()
        thread.join(timeout=5)


def test_raw_ws_bad_signature_hello_rejected(hub):
    base, _seed = hub
    from simple_websocket import Client
    ws = Client.connect(base.replace('http://', 'ws://')
                        + '/api/federation/ws')
    try:
        first = json.loads(ws.receive(timeout=5))
        assert first['type'] == 'challenge'
        wrong_seed, _ = fc.generate_keypair()
        payload = {'protocol': 1, 'memberId': 'm-loop', 'name': 'Loop',
                   'challenge': first['payload']['challenge'],
                   'ts': int(time.time()), 'scope': SCOPE, 'report': {}}
        payload['signature'] = fc.b64u(fc.sign(
            wrong_seed, federation_ws.hello_signed_bytes(payload)))
        ws.send(json.dumps({'id': 'h-bad', 'type': 'hello',
                            'payload': payload}))
        reply = json.loads(ws.receive(timeout=5))
        assert reply['type'] == 'error'
        assert 'm-loop' not in federation_ws_hub.registry().connections
    finally:
        try:
            ws.close()
        except Exception:
            pass  # 服务端先断连时 close 抛 ConnectionClosed (竞态)
