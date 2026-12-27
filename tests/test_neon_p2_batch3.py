# -*- coding: utf-8 -*-
"""Batch 3 (P2) 外部智能体减负回归测试：
1. >24h 待确认续接队列 API/CLI + task-list --stale + task-bulk-close --stale
2. default + 项目级安全白名单模板（只读/项目内写放行、越界审批、硬 deny 与只读续接轮不受影响）
3. 一站式 ops-summary + EasyTier/FRP/Hub/WS 分层链路自检（不误报 Deskport 断连）
4. events/stream 409 退避与上限 + WS 单活租约/顶替退避 + auth.login 持久化会话与无 Cookie 告警
5. UTF-8 中文零乱码校验
"""
import importlib.util
import io
import json
import os
import pathlib
import time
from datetime import timedelta

import pytest

import auth as authMod
import config as configMod
from app import create_app
from modules import (ops_summary, stream_backoff, task_policy,
                     task_policy_preset, tasks_api)
from modules import tasks_store as store
from modules.federation import crypto as fc
from modules.federation.client import FederationClient
from modules.federation.report import ws_status_rows
from modules.federation.ws import hello_signed_bytes, load_identity, sign_frame
from modules.federation.ws_hub import HubRegistry

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def p2_app(tmp_path, monkeypatch):
    cfg_path = tmp_path / 'config.json'
    cfg_path.write_text(json.dumps({
        'password': 'secret-pass',
        'stateDirName': 'dp-p2-test',
        'agentTokens': [{'id': 't1', 'name': 'lead-bot', 'hash': 'x', 'scope': 'full'}],
    }), encoding='utf-8')
    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfg_path))
    monkeypatch.setattr(configMod, 'stateDir', lambda: str(tmp_path / 'state'))
    os.makedirs(tmp_path / 'state', exist_ok=True)
    store.repo.tasks = {}
    store.repo._loaded = True
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    app.config['TESTING'] = True
    return app, tmp_path


def _authed_client(app):
    c = app.test_client()
    with c.session_transaction() as s:
        s['authenticated'] = True
    return c


# ---- 1. 待确认续接队列 + stale 筛选 + CLI ----

def test_resume_pending_queue_and_actions(p2_app, monkeypatch):
    app, _tmp = p2_app
    now = time.time()
    store.repo.put({
        'id': 't-pend-1', 'title': '超限任务1', 'status': 'paused',
        'node': 'local', 'createdAt': now - 40 * 3600,
        'lastActiveAt': now - 30 * 3600, 'resumePendingConfirm': True,
        'resumePendingAt': now - 60, 'resumePendingIdleHours': 30.0,
    })
    store.repo.put({
        'id': 't-pend-2', 'title': '超限任务2', 'status': 'paused',
        'node': 'local', 'createdAt': now - 10 * 86400,
        'lastActiveAt': now - 9 * 86400, 'resumePendingConfirm': True,
        'resumePendingAt': now - 120, 'resumePendingIdleHours': 216.0,
    })
    store.repo.put({
        'id': 't-fresh', 'title': '新鲜任务', 'status': 'waiting',
        'node': 'local', 'createdAt': now - 60, 'lastActiveAt': now - 60,
    })
    store.repo.save()

    c = _authed_client(app)
    r = c.get('/api/tasks/resume-pending')
    assert r.status_code == 200
    body = r.get_json()
    assert body['total'] == 2
    assert [t['id'] for t in body['tasks']] == ['t-pend-2', 't-pend-1']

    rs = c.get('/api/tasks?stale=1')
    assert rs.status_code == 200
    assert [t['id'] for t in rs.get_json()['tasks']] == ['t-pend-2']
    rp = c.get('/api/tasks?resumePending=1')
    assert rp.status_code == 200
    assert len(rp.get_json()['tasks']) == 2

    rc = c.post('/api/tasks/t-pend-2/resume-pending/action', json={'action': 'close'})
    assert rc.status_code == 200
    assert rc.get_json()['task']['status'] == 'closed'
    assert store.repo.get('t-pend-2')['resumePendingConfirm'] is False

    delivered = {}
    def fake_deliver(tid, text, mode='queue'):
        delivered.update({'tid': tid, 'text': text, 'mode': mode})
        return {'ok': True, 'queued': True}, 200
    monkeypatch.setattr(tasks_api, 'deliverMessage', fake_deliver)
    rr = c.post('/api/tasks/t-pend-1/resume-pending/action',
                json={'action': 'resume', 'mode': 'readonly'})
    assert rr.status_code == 200
    assert delivered['tid'] == 't-pend-1'
    t1 = store.repo.get('t-pend-1')
    assert t1['resumePendingConfirm'] is False
    assert t1['mode'] == 'default'
    assert t1['_resumeGuard'] == 'readonly'


def test_p2_cli_commands(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        'deskport_cli_p2', os.path.join(REPO, 'sdk', 'deskport_cli.py'))
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    cfg = tmp_path / 'cli.json'
    cfg.write_text(json.dumps({'default': 'hub', 'profiles': {
        'hub': {'url': 'http://hub:6789', 'token': 'tok', 'node': 'local'}}}), encoding='utf-8')
    monkeypatch.setattr(cli, 'CONFIG', str(cfg))
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_open(req, timeout=30):
        calls.append((req.get_method(), req.full_url,
                      json.loads(req.data) if req.data else None))
        return Resp(json.dumps({'ok': True, 'tasks': [], 'links': {}, 'nodes': []}).encode())

    monkeypatch.setattr(cli.urllib.request, 'urlopen', fake_open)
    cli.main(['task-list', '--stale', '--resume-pending'])
    assert 'stale=1' in calls[-1][1] and 'resumePending=1' in calls[-1][1]

    cli.main(['task-bulk-close', '--stale'])
    assert calls[-1][0] == 'POST' and calls[-1][1].endswith('/api/tasks/bulk-close')
    assert calls[-1][2]['dryRun'] is True and calls[-1][2]['olderThanDays'] == 7.0

    cli.main(['task-resume-queue', '--json'])
    assert calls[-1][0] == 'GET' and calls[-1][1].endswith('/api/tasks/resume-pending')

    cli.main(['task-resume-queue', '--resume', 't1', '--mode', 'readonly'])
    assert calls[-1][0] == 'POST' and calls[-1][1].endswith('/api/tasks/t1/resume-pending/action')
    assert calls[-1][2]['action'] == 'resume' and calls[-1][2]['mode'] == 'readonly'

    cli.main(['policy-presets'])
    assert calls[-1][1].endswith('/api/tasks/policy-presets')

    cli.main(['ops-summary', '--probe'])
    assert calls[-1][1].endswith('/api/agent/ops/summary?probe=1')


# ---- 2. default + 安全白名单模板 ----

def test_safe_whitelist_preset_and_invariants(p2_app):
    app, tmp_path = p2_app
    proj_dir = str(tmp_path / 'proj')
    os.makedirs(proj_dir, exist_ok=True)

    assert task_policy_preset.defaultMode() == 'default'
    pol = task_policy_preset.resolvePolicy({}, 'default', cwd=proj_dir)
    assert pol['preset'] == 'safe-default'
    assert proj_dir in pol['allowPaths']

    assert task_policy.evaluate(pol, kind='execute', args={'command': 'git status'}, cwd=proj_dir)[0] == 'allow'
    assert task_policy.evaluate(pol, kind='execute', args={'command': 'pytest -q'}, cwd=proj_dir)[0] == 'allow'
    assert task_policy.evaluate(pol, kind='edit', name='Edit',
                                paths=[os.path.join(proj_dir, 'a.py')], cwd=proj_dir)[0] == 'allow'
    assert task_policy.evaluate(pol, kind='edit', name='Edit',
                                paths=[str(tmp_path / 'outside.py')], cwd=proj_dir)[0] == 'ask'
    assert task_policy.evaluate(pol, kind='execute', args={'command': 'git push origin main'}, cwd=proj_dir)[0] == 'ask'
    dangerous = 'rm ' + '-rf /'
    assert task_policy.evaluate(pol, kind='execute', args={'command': dangerous}, cwd=proj_dir) == ('deny', 'hard-deny:command')
    ro_pol = dict(pol, resumeGuard='readonly')
    assert task_policy.evaluate(ro_pol, kind='execute', args={'command': 'git status'}, cwd=proj_dir) == ('deny', 'resume-guard:readonly')
    assert task_policy.evaluate(ro_pol, kind='edit', name='Edit',
                                paths=[os.path.join(proj_dir, 'a.py')], cwd=proj_dir) == ('deny', 'resume-guard:readonly')
    assert task_policy.evaluate(ro_pol, kind='read', name='Read', cwd=proj_dir)[0] == 'allow'

    c = _authed_client(app)
    r = c.get('/api/tasks/policy-presets')
    assert r.status_code == 200
    data = r.get_json()
    assert data['defaultMode'] == 'default' and 'safe-default' in data['presets']


# ---- 3. 一站式 ops-summary + 分层链路自检 ----

def test_ops_summary_and_layered_links(p2_app):
    app, _tmp = p2_app
    diag = ops_summary.diagnose_links(probe=False, overrides={
        'hub': {'ok': True, 'status': 'ok'},
        'easytier': {'ok': False, 'status': 'down'},
        'frp': {'ok': True, 'status': 'ok'},
        'ws_federation': {'ok': True, 'status': 'ok'},
    })
    assert diag['overallStatus'] == 'degraded'
    assert diag['deskportReachable'] is True
    assert 'easytier' in diag['downPaths']
    assert '未断连' in diag['message']

    diag_iso = ops_summary.diagnose_links(probe=False, overrides={
        'hub': {'ok': True, 'status': 'ok'},
        'easytier': {'ok': False, 'status': 'down'},
        'frp': {'ok': False, 'status': 'down'},
        'ws_federation': {'ok': False, 'status': 'down'},
    })
    assert diag_iso['overallStatus'] == 'isolated'
    assert diag_iso['deskportReachable'] is True

    c = _authed_client(app)
    r = c.get('/api/agent/ops/summary')
    assert r.status_code == 200
    s = r.get_json()
    assert set(('nodes', 'tasks', 'disk', 'links', 'ws', 'auth')).issubset(s.keys())


# ---- 4. 409 退避上限 + WS 单活租约顶替 + auth.login 持久化与无 Cookie 告警 ----

def test_stream_409_backoff_and_cap():
    assert stream_backoff.classify_409('{"error":"会话已归档，请 resume"}') == 'archived'
    assert stream_backoff.classify_409('会话正在执行，请稍候') == 'transient'
    assert stream_backoff.next_409_delay(1) == 2.0
    assert stream_backoff.next_409_delay(2) == 4.0
    assert stream_backoff.next_409_delay(3) == 8.0
    assert stream_backoff.next_409_delay(4) is None


def test_ws_single_active_lease_and_client_bye_backoff(p2_app):
    seed, pub = fc.generate_keypair()
    reg = HubRegistry(lambda mid: pub if mid == 'xmu' else None)

    def _hello(inst_id):
        ch = reg.issue_challenge('127.0.0.1')
        payload = {'protocol': 1, 'memberId': 'xmu', 'name': 'XMU',
                   'challenge': ch, 'ts': int(time.time()),
                   'instanceId': inst_id, 'scope': {}, 'report': {}}
        payload['signature'] = fc.b64u(fc.sign(seed, hello_signed_bytes(payload)))
        return {'id': 'h1', 'type': 'hello', 'payload': payload}

    sent1, sent2 = [], []
    c1, err1 = reg.handle_hello(_hello('inst-a'), sent1.append)
    assert c1 is not None and not err1 and c1.lease_id.startswith('lease-')
    c2, err2 = reg.handle_hello(_hello('inst-b'), sent2.append)
    assert c2 is not None and not err2 and c2.lease_id != c1.lease_id
    bye = [f for f in sent1 if f.get('type') == 'bye']
    assert bye and bye[0]['payload']['reason'] == 'replaced'
    assert bye[0]['payload']['replaceReason'] == 'duplicate_instance_conflict'
    assert bye[0]['payload']['retryAfterSec'] >= 5.0

    rows = ws_status_rows(reg.connections.values())
    assert rows[0]['leaseId'] == c2.lease_id
    assert rows[0]['replaceCount'] == 1
    assert rows[0]['lastReplaceReason'] == 'duplicate_instance_conflict'

    ident = load_identity()
    fc_client = FederationClient('http://hub:6789', 'xmu', 'XMU',
                                 pinned_public=ident['public'])
    bye_frame = sign_frame({'type': 'bye', 'payload': {
        'reason': 'replaced', 'replaceReason': 'duplicate_instance_conflict',
        'retryAfterSec': 12.0}})
    assert fc_client._prepare(bye_frame) is None
    assert fc_client._last_bye_reason == 'replaced'
    assert fc_client._last_bye_retry_after == 12.0


def test_auth_persistent_session_and_repeated_login_hint(p2_app):
    app, _tmp = p2_app
    assert app.config['PERMANENT_SESSION_LIFETIME'] == timedelta(days=7)
    authMod.loginOkHits.clear()
    authMod.loginAttempts.clear()
    for k in authMod.loginStatsCounter:
        authMod.loginStatsCounter[k] = 0

    c = app.test_client()
    r = c.post('/login', data={'password': 'secret-pass'})
    assert r.status_code == 302
    assert 'Max-Age' in (r.headers.get('Set-Cookie') or '') or 'Expires' in (r.headers.get('Set-Cookie') or '')

    last_resp = None
    for _ in range(6):
        fresh = app.test_client()
        last_resp = fresh.post('/login', data={'password': 'secret-pass'})
        assert last_resp.status_code == 302
    assert last_resp.headers.get('X-Deskport-Session-Hint') == 'reuse-cookie'
    assert authMod.loginStats()['repeatedBurst'] >= 1


# ---- 5. UTF-8 零乱码检查 ----

def test_batch3_files_utf8_no_mojibake():
    targets = [
        'modules/task_policy_preset.py',
        'modules/ops_summary.py',
        'modules/task_p2_api.py',
        'modules/federation/ws_lease.py',
        'modules/stream_backoff.py',
        'docs/agent-api.md',
        'docs/agent-kit.md',
        '.agents/skills/deskport/SKILL.md',
        'docs/ai-handoff.md',
    ]
    for rel in targets:
        txt = pathlib.Path(REPO, rel).read_text(encoding='utf-8')
        cjk = sum(1 for ch in txt if '一' <= ch <= '鿿')
        assert cjk > 20, f'{rel} CJK too low: {cjk}'
        assert chr(0xFFFD) not in txt, f'{rel} contains U+FFFD'
        assert '??' not in txt, f'{rel} contains ?? mojibake'
