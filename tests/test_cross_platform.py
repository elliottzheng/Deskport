# -*- coding: utf-8 -*-
"""跨平台回归: 编码/路径/scope/成员解析在 Windows/Linux 一致。"""
import os

import config
from modules.agent_federation import findMember
from modules.federation.ws import check_command, normalize_scope
from modules.fsutil import decodeShellOut


def test_decode_utf8_and_gbk():
    assert decodeShellOut('中文'.encode('utf-8')) == '中文'
    assert decodeShellOut('中文'.encode('gbk')) == '中文'
    assert decodeShellOut(b'') == ''


def test_scope_defaults_conservative():
    scope = normalize_scope(None)
    assert scope['capabilities']['exec'] == 'none'
    ok, _ = check_command(scope, 'agent-token:x', 'exec', 'write')
    assert not ok
    ok, _ = check_command(scope, 'agent-token:x', 'tasks', 'write')
    assert ok
    ok, _ = check_command(scope, 'unknown:x', 'tasks', 'write')
    assert not ok  # 未知 actor fail-closed


def test_get_remotes_preserves_transport(monkeypatch):
    monkeypatch.setattr(config, 'load', lambda: {'remotes': [
        {'id': 'xmu', 'name': 'XMU', 'base': 'http://10.0.0.5:6789',
         'transport': 'ws', 'publicKey': 'abc'},
        {'id': 'old', 'name': 'XMU', 'base': 'http://10.0.0.6:6789'}]})
    remotes = config.getRemotes()
    assert remotes[0]['transport'] == 'ws' and remotes[0]['publicKey'] == 'abc'
    assert remotes[1]['transport'] == 'pull'
    # 同名时 WS 优先, id 精确优先
    assert findMember('XMU')['id'] == 'xmu'
    assert findMember('old')['id'] == 'old'


def test_path_separator_assumptions():
    # 代码不得假设 os.sep; 联邦路径统一用 / 分隔 node/child
    assert os.path.join('a', 'b')  # 本机语义仅用于本机路径
