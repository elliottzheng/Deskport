# -*- coding: utf-8 -*-
"""审阅报告 REVIEW-20261226 逐项回归。"""
import os
import stat
import sys

import pytest

import config
from modules.federation import crypto as fc
from modules.federation.client import FederationClient
from modules.federation.ws import (load_identity, normalize_scope,
                                   sign_frame, verify_frame)


def _client(handlers=None):
    return FederationClient('http://hub:6789', 'm1', 'M1',
                            handlers=handlers or {'exec.run': lambda p, a: {'exit': 0}},
                            pinned_public=load_identity()['public'],
                            scope={'capabilities': {'exec': 'write'}})


def test_p0_1_forged_and_replay_frames_rejected():
    client = _client()
    forged = {'id': 'x', 'type': 'exec.run', 'actor': 'lead:1', 'payload': {}}
    with pytest.raises(ConnectionError):
        client.handle_frame(forged)
    frame = sign_frame({'id': 'r', 'type': 'exec.run', 'actor': 'lead:1',
                        'payload': {}})
    assert client.handle_frame(frame)['payload'] == {'exit': 0}
    with pytest.raises(ConnectionError):   # nonce 重放
        client.handle_frame(frame)
    tampered = sign_frame({'id': 'r2', 'type': 'exec.run',
                           'actor': 'lead:1', 'payload': {}})
    tampered['actor'] = 'hub-owner'
    with pytest.raises(ConnectionError):
        client.handle_frame(tampered)
    ok, _ = verify_frame(sign_frame({'type': 'welcome', 'payload': {}}),
                         load_identity()['public'])
    assert ok


def test_p1_2_empty_base_ws_remote_kept(monkeypatch):
    monkeypatch.setattr(config, 'load', lambda: {'remotes': [
        {'id': 'nat1', 'name': 'NAT', 'base': '', 'transport': 'ws',
         'publicKey': 'abc'},
        {'id': 'old', 'name': 'Old', 'base': '', 'transport': 'pull'}]})
    remotes = config.getRemotes()
    assert [r['id'] for r in remotes] == ['nat1']


def test_p0_4_p1_3_member_handlers():
    from modules.federation.member import handlers
    seen = {}

    class FakeApp:
        def app_context(self):
            from contextlib import contextmanager
            @contextmanager
            def cm():
                seen['ctx'] = True
                yield
            return cm()
    import modules.tasks_api as tasks_api
    orig = tasks_api.createTaskResponse
    tasks_api.createTaskResponse = lambda data: ({'id': 't1'}, 201)
    try:
        result = handlers(app=FakeApp())['task.create'](
            {'prompt': 'hi', 'evil': 1}, 'lead:1')
    finally:
        tasks_api.createTaskResponse = orig
    assert seen['ctx'] and result['status'] == 201
    out = handlers()['exec.run']({'command': 'exit 3'}, 'lead:1')
    assert out['exit'] == 3 and 'out' in out and 'err' in out


def test_p0_3_posix_imports():
    import modules.state  # noqa
    import modules.state_owner  # noqa
    import modules.winenv  # noqa
    if sys.platform != 'win32':
        assert modules.state.msvcrt is None
        # winreg 可能被测试运行器桩注入; 真实 POSIX 无桩时为 None
    text = open('pyproject.toml', encoding='utf-8').read()
    assert "pywinpty>=3.1; sys_platform == 'win32'" in text
    assert 'deskport = "sdk.deskport_cli:main"' in text


def test_p1_8_cli_login_file_0600(tmp_path, monkeypatch):
    from modules import cli_login
    monkeypatch.setattr(cli_login, '_path',
                        lambda: str(tmp_path / 'cli-login.json'))
    cli_login._save({'a': {'token': 'secret'}})
    if os.name == 'posix':
        mode = stat.S_IMODE(os.stat(tmp_path / 'cli-login.json').st_mode)
        assert mode == 0o600


def test_p2_1_scope_intersect():
    from modules.federation.ws_hub import intersect_scope
    old = normalize_scope({'capabilities': {'exec': 'read', 'terminal': True,
                                            'apps': ['a']},
                           'actors': {'lead:*': 'read'}})
    new = normalize_scope({'capabilities': {'exec': 'write', 'terminal': True,
                                            'update': True, 'apps': ['a', 'b']},
                           'actors': {'lead:*': 'full-scope',
                                      'agent-token:x': 'full-scope'}})
    out = intersect_scope(old, new)
    assert out['capabilities']['exec'] == 'read'
    assert out['capabilities']['apps'] == ['a']
    assert out['actors']['lead:*'] == 'read'
    assert 'agent-token:x' not in out['actors']


def test_p2_2_p2_3_cli_status_and_profile():
    text = open('sdk/deskport_cli.py', encoding='utf-8').read()
    assert '/api/agent/handbook?format=json' in text
    assert "result.get('instanceId') or args.name" in text


def test_p2_6_posix_case_sensitive(monkeypatch):
    if os.name != 'posix':
        pytest.skip('posix only')
    from modules import kimi_acp
    monkeypatch.setattr(kimi_acp, '_run_session_list', lambda: [
        {'id': '1', 'workDir': '/srv/App'}, {'id': '2', 'workDir': '/srv/app'}],
        raising=False)
    # 直接验 normcase 语义被使用: 源码不再 lower
    src = open('modules/kimi_acp.py', encoding='utf-8').read()
    assert 'normcase' in src and ".lower()" not in src.split('wanted')[1][:400]


def test_p1_14_client_singleton(monkeypatch):
    from modules.federation import core as federation
    stopped = []
    class FakeClient:
        def __init__(self, *a, **k): pass
        def run_forever(self): pass
        def stop(self): stopped.append(True)
    monkeypatch.setattr('modules.federation.client.FederationClient', FakeClient)
    monkeypatch.setattr('modules.federation.ws.load_identity',
                        lambda: {'hubBase': 'http://h:1', 'memberId': 'm1'})
    federation._memberClient = None
    federation.start_member_client(force=True)
    first = federation._memberClient
    federation.start_member_client()          # 非 force 不新建
    assert federation._memberClient is first and not stopped
    federation.start_member_client(force=True)  # force 先停旧
    assert stopped == [True]
    federation._memberClient = None


def test_p1_9_ticket_member_required():
    from modules.federation.ws import issue_direct_ticket
    with pytest.raises(ValueError):
        issue_direct_ticket('lead:1')
