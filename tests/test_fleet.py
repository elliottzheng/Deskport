# -*- coding: utf-8 -*-
"""机群观测 — 成员摘要、hub 拉取合并、离线判定与告警、页面路由。

设计前提（主人 2026-11-17 拍板）：操作全在 hub，配置只在 hub 一处，成员
不需要知道 hub 地址；所以这里没有成员侧的上报代码，只有 hub 拉 + 状态落盘。
"""
import json

import pytest

import config
from modules import fleet


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'stateDir', lambda: str(tmp_path))
    return tmp_path


@pytest.fixture()
def client(state, monkeypatch):
    from app import create_app
    app, _sock = create_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        yield c


def remote(mid='b', base='http://b:6789', token='tok-b', name='B机'):
    return {'id': mid, 'name': name, 'base': base, 'token': token,
            'terminal': True, 'files': False, 'filesWrite': False,
            'apps': [], 'models': [], 'model': ''}


def test_member_summary_shape(client):
    data = client.get('/api/federation/summary').get_json()
    assert data['build'] == fleet.meta.BUILD
    assert isinstance(data['services'], list)
    assert 'runningTasks' in data and 'disk' in data
    assert data['uptimeSeconds'] >= 0


def test_fleet_view_merges_config_and_state(state, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [remote()])
    monkeypatch.setattr(fleet, '_probe',
                        lambda r: (True, {'build': 'x1', 'services': [], 'disk': {}}, '', 12))
    state_data = fleet.machines()
    # 第一行是 hub 自己（控制面自身的服务状态同样要被看见）
    assert state_data['machines'][0]['id'] == ''
    assert state_data['machines'][0]['self'] is True
    row_b = [m for m in state_data['machines'] if m['id'] == 'b'][0]
    assert row_b['name'] == 'B机' and row_b['ok'] is True
    assert row_b['summary']['build'] == 'x1' and row_b['latencyMs'] == 12
    # 落到状态文件，下次页面不用重新探（60 秒节流）
    saved = json.loads((state / 'fleet.json').read_text(encoding='utf-8'))
    assert 'b' in saved['machines']


def test_offline_counts_then_alerts(state, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [remote()])
    monkeypatch.setattr(fleet, '_probe', lambda r: (False, {}, 'timed out', 0))
    for _ in range(fleet.ALERT_AFTER - 1):
        fleet.poll(force=True)
    row = [m for m in fleet.machines()['machines'] if m['id'] == 'b'][0]
    assert row['ok'] is False and row['fails'] == fleet.ALERT_AFTER - 1
    assert row['alert'] is False
    fleet.poll(force=True)
    row = [m for m in fleet.machines()['machines'] if m['id'] == 'b'][0]
    assert row['fails'] == fleet.ALERT_AFTER and row['alert'] is True
    assert row['error'] == 'timed out'


def test_back_online_clears_alert(state, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [remote()])
    monkeypatch.setattr(fleet, '_probe', lambda r: (False, {}, 'down', 0))
    for _ in range(fleet.ALERT_AFTER):
        fleet.poll(force=True)
    monkeypatch.setattr(fleet, '_probe',
                        lambda r: (True, {'build': 'ok-1', 'services': []}, '', 5))
    fleet.poll(force=True)
    row = [m for m in fleet.machines()['machines'] if m['id'] == 'b'][0]
    assert row['ok'] is True and row['fails'] == 0 and row['alert'] is False
    assert row['ageSeconds'] is not None and row['ageSeconds'] >= 0


def test_throttle_skips_second_probe(state, monkeypatch):
    calls = []
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [remote()])

    def probe(r):
        calls.append(1)
        return True, {'build': 'x'}, '', 1

    monkeypatch.setattr(fleet, '_probe', probe)
    fleet.poll(force=True)
    fleet.poll()
    assert len(calls) == 1


def test_removed_remote_disappears(state, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [remote()])
    monkeypatch.setattr(fleet, '_probe', lambda r: (True, {'build': 'x'}, '', 1))
    fleet.poll(force=True)
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [])
    fleet.poll(force=True)
    # hub 行恒在；成员行随 remotes 删除而消失
    members = [m for m in fleet.machines()['machines'] if m['id']]
    assert members == []
    saved = json.loads((state / 'fleet.json').read_text(encoding='utf-8'))
    assert saved['machines'] == {}


def test_fleet_page_and_api_routes(client, monkeypatch):
    monkeypatch.setattr(fleet.federation, 'remotes', lambda: [remote()])
    monkeypatch.setattr(fleet, '_probe', lambda r: (True, {'build': 'x'}, '', 1))
    # 旧页面地址会 302 到壳内视图；壳用 embed=1 取同一份 HTML
    assert client.get('/fleet').status_code == 302
    assert client.get('/fleet?embed=1').status_code == 200
    data = client.get('/api/fleet').get_json()
    assert [m['id'] for m in data['machines'] if m['id'] == 'b']
    assert client.post('/api/fleet/refresh').status_code == 200
