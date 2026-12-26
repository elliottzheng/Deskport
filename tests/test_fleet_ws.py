# -*- coding: utf-8 -*-
"""机群页 WS 成员：不走 HTTP 探测、看 ws_status；同名 pull+WS 合并一行。"""
import time

import pytest

import config
from modules import fleet


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    return tmp_path


def ws_remote(mid='xmu', name='XMU'):
    return {'id': mid, 'name': name, 'base': '', 'token': '',
            'transport': 'ws', 'publicKey': 'pk'}


def pull_remote(mid='r3k611s', name='XMU'):
    return {'id': mid, 'name': name, 'base': 'http://xmu:6789',
            'token': 'tok'}


def no_probe(monkeypatch):
    def boom(r):
        raise AssertionError('WS 成员不应走 HTTP 探测: %r' % (r,))
    monkeypatch.setattr(fleet, '_probe', boom)


def test_ws_online_from_ws_status(state, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [ws_remote()])
    no_probe(monkeypatch)
    now = int(time.time())
    monkeypatch.setattr(fleet, '_wsStatus', lambda: {
        'xmu': {'id': 'xmu', 'name': 'XMU', 'online': True,
                'lastSeen': now, 'scope': {'exec': 'write', 'tasks': 'write'}}})
    rows = fleet.machines()['machines']
    row = [m for m in rows if m['id'] == 'xmu'][0]
    assert row['ok'] is True and row['transport'] == 'ws'
    assert row['lastSeen'] == now and row['scope']['exec'] == 'write'
    assert row['error'] == '' and row['fails'] == 0
    assert rows[0]['transport'] == 'local'


def test_ws_offline_and_never_connected(state, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [ws_remote()])
    no_probe(monkeypatch)
    monkeypatch.setattr(fleet, '_wsStatus', lambda: {})
    fleet.poll(force=True)
    row = [m for m in fleet.machines()['machines'] if m['id'] == 'xmu'][0]
    assert row['ok'] is False and row['transport'] == 'ws'
    assert row['error'] == 'WS 未连接' and row['fails'] == 1
    # 有连接记录但超时：报 WS 离线并保留 lastSeen
    old = int(time.time()) - 3600
    monkeypatch.setattr(fleet, '_wsStatus', lambda: {
        'xmu': {'id': 'xmu', 'online': False, 'lastSeen': old, 'scope': {}}})
    fleet.poll(force=True)
    row = [m for m in fleet.machines()['machines'] if m['id'] == 'xmu'][0]
    assert row['error'] == 'WS 离线' and row['lastSeen'] == old
    assert row['ageSeconds'] >= 3600


def test_same_name_pull_and_ws_merge_one_row(state, monkeypatch):
    # pull 在前、WS 在后（真实登记顺序）也要只剩 WS 一行
    monkeypatch.setattr(fleet.federation, 'remotes',
                        lambda: [pull_remote(), ws_remote()])
    monkeypatch.setattr(fleet, '_probe',
                        lambda r: (True, {'build': 'x'}, '', 3))
    monkeypatch.setattr(fleet, '_wsStatus', lambda: {
        'xmu': {'id': 'xmu', 'online': True,
                'lastSeen': int(time.time()), 'scope': {}}})
    rows = [m for m in fleet.machines()['machines'] if m['id']]
    assert len(rows) == 1
    assert rows[0]['id'] == 'xmu' and rows[0]['transport'] == 'ws'
    assert rows[0]['ok'] is True
    assert rows[0]['legacy'] == [{'id': 'r3k611s', 'transport': 'pull',
                                  'base': 'http://xmu:6789', 'ok': True}]


def test_pull_only_row_marked_pull(state, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes',
                        lambda: [pull_remote(mid='win4710', name='i7-4710MQ')])
    monkeypatch.setattr(fleet, '_probe',
                        lambda r: (True, {'build': 'x'}, '', 3))
    row = [m for m in fleet.machines()['machines'] if m['id']][0]
    assert row['transport'] == 'pull' and row['ok'] is True
    assert 'legacy' not in row


def test_deleted_remote_not_shown(state, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes',
                        lambda: [pull_remote(), ws_remote()])
    monkeypatch.setattr(fleet, '_probe',
                        lambda r: (True, {'build': 'x'}, '', 3))
    monkeypatch.setattr(fleet, '_wsStatus', lambda: {
        'xmu': {'id': 'xmu', 'online': True,
                'lastSeen': int(time.time()), 'scope': {}}})
    fleet.poll(force=True)
    # 旧 pull 条目被删后只剩 WS 行且无 legacy；WS 也删后成员行全消失
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [ws_remote()])
    fleet.poll(force=True)
    rows = [m for m in fleet.machines()['machines'] if m['id']]
    assert [r['id'] for r in rows] == ['xmu'] and rows[0]['legacy'] == []
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [])
    fleet.poll(force=True)
    assert [m for m in fleet.machines()['machines'] if m['id']] == []


def test_fleet_scope_text_parses_capabilities():
    """fleet.js scopeText 解析嵌套 capabilities (normalize_scope 形状),
    不能把 nodes/capabilities/actors 对象渲染成 [object Object]。"""
    import json
    import os
    import shutil
    import subprocess

    node = shutil.which('node')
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
  {scope: {nodes: ['local'], actors: {'hub-owner': 'full-scope'},
           capabilities: {tasks: 'write', exec: 'read', files: 'none',
                          terminal: true, update: false, apps: ['a', 'b']}}},
  {scope: {exec: 'write', tasks: 'write'}},
  {scope: {capabilities: {tasks: 'none', exec: 'none', files: 'off',
                          terminal: false, update: false, apps: []}}},
  {},
];
console.log(JSON.stringify(cases.map(c => methods.scopeText(c))));
'''
    out = subprocess.run(
        [node, '-e', script,
         os.path.join(root, 'frontend', 'assets', 'js', 'fleet.js')],
        capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [
        '共享 tasks=write exec=read terminal apps=a,b',
        '共享 tasks=write exec=write', '', '']
