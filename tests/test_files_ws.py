# -*- coding: utf-8 -*-
"""WS 成员文件页可见+只读浏览 (file.call)。"""
import config
from modules.federation import core, member


def test_file_machines_includes_online_ws_with_files_scope(monkeypatch):
    monkeypatch.setattr(config, 'getRemotes', lambda: [
        {'id': 'xmu', 'name': 'XMU', 'transport': 'ws', 'files': False},
        {'id': 'off', 'name': 'OFF', 'transport': 'ws', 'files': False},
        {'id': 'pull1', 'name': 'P', 'transport': 'pull', 'files': True,
         'filesWrite': False}])
    from modules.federation import ws_hub
    monkeypatch.setattr(ws_hub, 'ws_status', lambda: [
        {'id': 'xmu', 'online': True,
         'scope': {'capabilities': {'files': 'read'}}},
        {'id': 'off', 'online': False,
         'scope': {'capabilities': {'files': 'read'}}}])
    ids = [m['id'] for m in core.fileMachines()]
    assert ids == ['', 'xmu', 'pull1']


def test_file_call_rejects_non_readonly():
    r = member._file_call({'path': '/api/files/upload'}, 'hub-owner', app=object())
    assert r['status'] == 400
    r = member._file_call({'path': '/api/tasks'}, 'hub-owner', app=object())
    assert r['status'] == 400
