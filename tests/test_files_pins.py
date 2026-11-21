# -*- coding: utf-8 -*-
"""快速访问 pins 联邦化测试 — machine 字段存取、旧条目兼容、pins 永不转发。

pin 数据只存 hub 本机（files_pins.json），成员端没有也不需要任何新端点；
条目新增可选 machine 字段（联邦成员 id），缺省/空/非字符串 = 本机，
与旧条目（无该字段）同型，加载兼容不迁移。
"""
import json

import pytest

import config
from app import create_app


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    """已登录的中枢 test client; pins 状态文件指到 tmp。"""
    monkeypatch.setattr(config, 'statePath',
                        lambda name: str(tmp_path / name))
    monkeypatch.setattr(config, 'getRemotes', lambda: [])
    app, _sock = create_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        yield c, tmp_path


def test_member_pin_roundtrip(hub):
    c, tmp = hub
    r = c.post('/api/files/pins', json={'pins': [
        {'path': '/mnt/sda1/materials', 'label': '成员资料', 'machine': 'ai-node-b'}]})
    assert r.status_code == 200
    assert r.get_json()['ok'] is True
    saved = json.loads((tmp / 'files_pins.json').read_text(encoding='utf-8'))
    assert saved[0]['machine'] == 'ai-node-b'
    got = c.get('/api/files/pins').get_json()['pins']
    assert got[0]['path'] == '/mnt/sda1/materials'
    assert got[0]['machine'] == 'ai-node-b'


def test_local_pin_has_no_machine_key(hub):
    c, tmp = hub
    r = c.post('/api/files/pins', json={'pins': [{'path': 'E:\\work'}]})
    assert r.status_code == 200
    assert 'machine' not in r.get_json()['pins'][0]
    assert 'machine' not in c.get('/api/files/pins').get_json()['pins'][0]


def test_malformed_entries_and_machine_dropped(hub):
    """坏条目沿用旧规则丢弃; machine 非字符串/空白不保留（视作本机）。"""
    c, tmp = hub
    r = c.post('/api/files/pins', json={'pins': [
        {'path': ''}, 'junk', None,
        {'path': 'C:\\data', 'machine': '   '},
        {'path': 'D:\\x', 'machine': 123},
    ]})
    assert r.status_code == 200
    pins = r.get_json()['pins']
    assert [p['path'] for p in pins] == ['C:\\data', 'D:\\x']
    assert all('machine' not in p for p in pins)


def test_old_pins_without_machine_load_unchanged(hub):
    c, tmp = hub
    (tmp / 'files_pins.json').write_text(json.dumps([
        {'path': 'C:\\Users\\me', 'label': '主目录'},
        {'path': 'D:\\docs', 'label': '文档'}]), encoding='utf-8')
    pins = c.get('/api/files/pins').get_json()['pins']
    assert pins == [{'path': 'C:\\Users\\me', 'label': '主目录'},
                    {'path': 'D:\\docs', 'label': '文档'}]


def test_pins_stay_hub_local_with_machine_param(hub):
    """machine 参数不把 pins 转发给成员: 成员不存在也 200，读写都是 hub 本机状态。"""
    c, tmp = hub
    r = c.post('/api/files/pins?machine=nonexistent', json={'pins': [
        {'path': 'E:\\a', 'label': 'a', 'machine': 'nonexistent'}]})
    assert r.status_code == 200
    r2 = c.get('/api/files/pins?machine=nonexistent')
    assert r2.status_code == 200
    assert r2.get_json()['pins'][0]['machine'] == 'nonexistent'


def test_non_list_pins_rejected(hub):
    c, tmp = hub
    r = c.post('/api/files/pins', json={'pins': 'not-a-list'})
    assert r.status_code == 400
