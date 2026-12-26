# -*- coding: utf-8 -*-
"""协议级三项: WS反向更新 / 直连验票 / 任务API走WS。"""
import io
import json
import zipfile

import pytest

import config
from modules import update_notes
from modules.federation import update as fed_update, member as federation_member
from modules.federation.ws import (HubRegistry, issue_direct_ticket,
                                   load_identity, normalize_scope,
                                   RevocationStore, verify_direct_ticket)
from modules.federation import crypto as fc


def _bundle(tmp_path):
    p = tmp_path / 'bundle.zip'
    with zipfile.ZipFile(p, 'w') as z:
        z.writestr('_manifest.json', json.dumps({'build': 'b1', 'commit': 'c1'}))
        z.writestr('app.py', '# x')
    return str(p)


def test_ws_update_offer_download_and_apply(tmp_path, monkeypatch):
    monkeypatch.setattr(update_notes, 'enabled', lambda: True)
    monkeypatch.setattr(update_notes, 'readStatus', lambda: {})
    monkeypatch.setattr(update_notes, 'updDir', lambda: str(tmp_path))
    monkeypatch.setattr(update_notes, 'inflightCount', lambda: 1)
    monkeypatch.setattr(update_notes, 'writeStatus', lambda **k: None)
    monkeypatch.setattr(update_notes.threading, 'Thread',
                        lambda *a, **k: type('T', (), {'start': lambda s: None})())
    src = _bundle(tmp_path)
    sha = update_notes.sha256File(src)

    class Resp:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def iter_content(self, n):
            yield open(src, 'rb').read()
    monkeypatch.setattr(update_notes.requests, 'get',
                        lambda url, **k: Resp())
    out = update_notes.receive_offer(
        {'build': 'b1', 'sha256': sha, 'urgency': 'normal',
         'downloadPath': '/api/federation/update/bundle',
         'downloadToken': 'tok'}, 'http://hub:6789')
    assert out['accepted'] is True and out['deferred'] is True
    bad = update_notes.receive_offer(
        {'downloadPath': '/etc/passwd', 'downloadToken': 'x'}, 'http://hub')
    assert bad['accepted'] is False


def test_hub_push_ws_uses_registry(monkeypatch, tmp_path):
    sent = {}
    class Reg:
        def call(self, mid, ftype, payload, actor, capability=None,
                 need='read', timeout=30):
            sent.update(mid=mid, ftype=ftype, payload=payload)
            return {'accepted': True, 'code': 202, 'build': 'b1'}
    monkeypatch.setattr('modules.federation.ws_hub.registry', lambda: Reg())
    src = _bundle(tmp_path)
    body, code = fed_update._pushRemoteWs(
        {'id': 'xmu', 'name': 'XMU'}, src, 'b1', 'sha', {'title': 't'})
    assert code == 202 and sent['ftype'] == 'update.offer'
    assert sent['payload']['downloadToken']
    assert fed_update._downloadTokens == {}  # 用后清理


def test_direct_ticket_member_binding_and_tier(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    ident = load_identity()
    ticket, claims = issue_direct_ticket('agent-token:muse',
                                         tier='full-scope', member='xmu')
    scope = normalize_scope({'actors': {'agent-token:muse': 'read'}})
    got, why = verify_direct_ticket(ticket, ident['public'], scope,
                                    RevocationStore(), member_id='xmu')
    assert got and got['effectiveTier'] == 'read'  # min(票据, actor)
    got, why = verify_direct_ticket(ticket, ident['public'], scope,
                                    RevocationStore(), member_id='i7')
    assert got is None and '绑定' in why
    rev = RevocationStore(); rev.revoke(jti=claims['jti'])
    got, why = verify_direct_ticket(ticket, ident['public'], scope, rev,
                                    member_id='xmu')
    assert got is None and '吊销' in why


def test_task_call_ws_dispatch(monkeypatch):
    from modules.tasks_federation import FederationTaskClient
    monkeypatch.setattr('modules.tasks_federation.findFederationMember',
                        lambda name: {'id': 'xmu', 'name': 'XMU',
                                      'transport': 'ws', 'base': ''})
    seen = {}
    class Reg:
        def call(self, mid, ftype, payload, actor, capability=None,
                 need='read', timeout=30):
            seen.update(ftype=ftype, payload=payload, need=need)
            return {'status': 200, 'body': {'status': 'waiting',
                                            'events': []}}
    monkeypatch.setattr('modules.federation.ws_hub.registry', lambda: Reg())
    client = FederationTaskClient(cwd='/x', member='XMU')
    status, data = client._call('GET', '/api/tasks/t1/events?after=0')
    assert status == 200 and seen['ftype'] == 'task.call'
    assert seen['payload']['path'].startswith('/api/tasks/t1/events')
    assert seen['need'] == 'read'       # GET 只读档 (Gemini P0-1)
    client._call('POST', '/api/tasks/t1/permission', {'decision': 'allow'})
    assert seen['need'] == 'write'      # 写操作才要 write 档


def test_member_task_call_rejects_non_task_path():
    out = federation_member._task_call(
        {'method': 'GET', 'path': '/api/settings'}, 'hub-owner', app=object())
    assert out['status'] == 400


@pytest.mark.parametrize('path', [
    '/api/tasks/../settings',           # .. 段逃逸
    '/api/tasks/t1/../../settings',
    '/api/tasks/%2e%2e/settings',       # 编码 .. 现形
    '/api/tasks/%252e%252e/settings',   # 双重编码 ..
    '/api/tasks/t1%2f..%2fsettings',    # 编码斜杠造段
    '/api/tasks\\..\\settings',         # 反斜杠
    '/api/tasks/t1\x00',                # 控制字符
    '/api/tasks/t1\nevents',
    '/api/tasksfoo',                    # 前缀冒充
    '//api/tasks',                      # 空段
    '/api/tasks//t1',
    '/api/tasks/./t1',
    '/api/tasks/',                      # 尾斜杠空段
    '/api/tasks/t1 events',             # 未编码空格
    'api/tasks/t1',                     # 非绝对路径
    '',
    None,
])
def test_member_task_call_path_whitelist(path):
    # app=object(): 若被放行 dispatch 会 AttributeError, 400 证明先拦后派
    out = federation_member._task_call(
        {'method': 'GET', 'path': path}, 'hub-owner', app=object())
    assert out['status'] == 400
    out = federation_member._task_call(
        {'method': 'DELETE', 'path': '/api/tasks/t1'}, 'hub-owner',
        app=object())
    assert out['status'] == 400


def test_member_task_call_internal_identity_not_owner_session():
    """受控内部身份 dispatch: actor 进审计, 不伪造主人会话; 外部伪造
    内部头 (猜密钥) 仍 401, 内部身份打任务面外路径 403。"""
    import auth
    from flask import Flask, g, jsonify, session
    app = Flask(__name__)
    auth.register(app)

    @app.route('/api/tasks/<task_id>', methods=['GET', 'POST'])
    def _task(task_id):
        return jsonify({'agent': getattr(g, 'agentTokenName', ''),
                        'sessionAuth': bool(session.get('authenticated'))})

    out = federation_member._task_call(
        {'method': 'GET', 'path': '/api/tasks/t1?events=1'},
        'hub-owner', app=app)
    assert out['status'] == 200
    assert out['body'] == {'agent': '联邦:ws:hub-owner',
                           'sessionAuth': False}
    out = federation_member._task_call(
        {'method': 'POST', 'path': '/api/tasks/t1', 'body': {}},
        'lead:abc', app=app)
    assert out['body']['agent'] == '联邦:ws:lead:abc'
    client = app.test_client()
    forged = client.get('/api/tasks/t1', headers={
        auth.INTERNAL_FEDERATION_HEADER: 'guess',
        'X-Deskport-From': 'ws%3Ahub-owner'})
    assert forged.status_code == 401
    outside = client.get(
        '/api/settings', headers=auth.internalFederationHeaders('hub-owner'))
    assert outside.status_code == 403
