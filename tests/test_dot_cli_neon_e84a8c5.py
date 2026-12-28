# -*- coding: utf-8 -*-
"""Neon 审 e84a8c5 整改回归：P0x3（inbox/wait 权限门、exec job 归属
ownerId、SSH Windows/联邦 shell）+ P1x7（幂等冲突、排队/长等上限、
日志锁、击杀边缘、附件核查、混跑 legacy、覆盖补齐）。"""
import json
import os
import stat
import subprocess
import threading
import time

import pytest

import config as configMod
from modules import (events as eventsMod, exec_job_runner, exec_job_store,
                     leads_inbox, leads_store, task_wait)

PASSWORD = 'pw-test-123'

@pytest.fixture
def env(tmp_path, monkeypatch):
    cfgfile = tmp_path / 'config.json'
    cfgfile.write_text(json.dumps({'password': PASSWORD}), encoding='utf-8')

    def statePathInTmp(filename):
        target = tmp_path / 'state' / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        return str(target)
    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfgfile))
    monkeypatch.setattr(configMod, 'statePath', statePathInTmp)
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    configMod._cache.update(mtime=None, data=None)
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    client = app.test_client()
    assert client.post('/login', data={'password': PASSWORD}).status_code == 302

    def newToken(name, scopes=None):
        body = {'name': name}
        if scopes is not None:
            body['scopes'] = scopes
        resp = client.post('/api/settings/agent-tokens',
                           data=json.dumps(body),
                           content_type='application/json')
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()['token']

    def register(name, token):
        resp = app.test_client().post(
            '/api/agent/lead', data=json.dumps({'name': name}),
            content_type='application/json',
            headers={'X-Agent-Token': token})
        assert resp.status_code in (200, 201), resp.get_json()
        return resp.get_json()['lead']
    tokA, tokB = newToken('甲'), newToken('乙')
    leadA, leadB = register('甲主管', tokA), register('乙主管', tokB)
    tokens = client.get('/api/settings/agent-tokens').get_json()['tokens']
    idA = [t['id'] for t in tokens if t['name'] == '甲'][0]
    return {'app': app, 'client': client, 'tokA': tokA, 'tokB': tokB,
            'leadA': leadA, 'leadB': leadB, 'idA': idA, 'tmp': tmp_path,
            'newToken': newToken}


def _post(env, path, body, token):
    return env['app'].test_client().post(
        path, data=json.dumps(body), content_type='application/json',
        headers={'X-Agent-Token': token})


def _get(env, path, token):
    return env['app'].test_client().get(path, headers={'X-Agent-Token': token})


def _insertJob(env, jobId, **over):
    rec = {'jobId': jobId, 'status': 'running', 'node': 'local', 'cwd': '',
           'shell': 'bash', 'kind': 'local', 'command': 'true',
           'createdAt': time.time(), 'startedAt': time.time(),
           'finishedAt': None, 'durationMs': None, 'timeoutSec': 30,
           'exitCode': None, 'timedOut': False, 'error': None,
           'httpStatus': None, 'pid': None, 'stdoutBytes': 0,
           'stderrBytes': 0, 'stdoutTruncated': False,
           'stderrTruncated': False, 'owner': '甲', 'ownerId': env['idA'],
           'lead': env['leadA']['id'], 'idempotencyKeyHash': ''}
    rec.update(over)
    root = exec_job_store.root()
    exec_job_store.registry(root)[jobId] = rec
    exec_job_store.persist(root, rec)
    return root, rec


# ---------------------------------------------------------------- P0-1

def test_inbox_wait_permission_gates(env):
    leads_inbox.append(env['leadA']['id'], 'up', 'notice', 'TOP_SECRET')
    # 受限令牌绑主管：403，不读全文（Neon Probe 1）
    restricted = env['newToken']('受限', scopes=['upload', 'share'])
    tokens = configMod.getAgentTokens()
    for entry in tokens:
        if entry.get('name') == '受限':
            entry['lead'] = env['leadA']['id']
    configMod.setAgentTokens(tokens)
    resp = _get(env, '/api/agent/leads/inbox/wait?since=0&timeout=0',
                restricted)
    assert resp.status_code == 403
    assert b'TOP_SECRET' not in resp.data
    # paused 主管 + 全权令牌：403；job 创建同样 403
    leads_store.update(env['leadA']['id'], {'status': 'paused'})
    try:
        resp = _get(env, '/api/agent/leads/inbox/wait?since=0&timeout=0',
                    env['tokA'])
        assert resp.status_code == 403
        assert resp.get_json()['code'] == 'lead_not_active'
        resp = _post(env, '/api/agent/exec/jobs', {'command': 'true'},
                     env['tokA'])
        assert resp.status_code == 403
        assert resp.get_json()['code'] == 'lead_not_active'
    finally:
        leads_store.update(env['leadA']['id'], {'status': 'active'})
    # 联邦令牌 kind=federation：403
    configMod.setFederationToken('fed-token-test')
    resp = env['app'].test_client().get(
        '/api/agent/leads/inbox/wait?since=0&timeout=0',
        headers={'X-Deskport-Token': 'fed-token-test'})
    assert resp.status_code == 403
    # 未绑定全权令牌：400
    unbound = env['newToken']('未绑')
    resp = _get(env, '/api/agent/leads/inbox/wait?since=0&timeout=0',
                unbound)
    assert resp.status_code == 400
    assert resp.get_json()['code'] == 'lead_not_bound'
    # 正常全权+active：200
    resp = _get(env, '/api/agent/leads/inbox/wait?since=0&timeout=0',
                env['tokA'])
    assert resp.status_code == 200


# ---------------------------------------------------------------- P0-2

def test_owned_owner_id_not_name(env):
    owned = exec_job_store.owned
    # Neon Probe 2a/2b 原样
    assert owned({'id': 'tok2', 'name': '', 'lead': ''},
                 {'owner': '', 'lead': ''}) is False
    assert owned({'id': 'tok_other', 'name': 'cli-agent', 'lead': 'ld_B'},
                 {'owner': 'cli-agent', 'lead': 'ld_A'}) is False
    # 同 id 放行、同主管放行、改名不丢
    assert owned({'id': 'tok1', 'name': 'renamed'},
                 {'ownerId': 'tok1', 'owner': 'cli-agent', 'lead': ''})
    assert owned({'id': 'tok9', 'lead': 'ld_A'},
                 {'ownerId': 'tok1', 'lead': 'ld_A'})
    # 合成条目：联邦同来源放行、异来源/空名不放行
    assert owned({'kind': 'federation', 'name': '联邦:XMU'},
                 {'ownerId': 'federation:联邦:XMU', 'lead': ''})
    assert not owned({'kind': 'federation', 'name': '联邦:EVIL'},
                     {'ownerId': 'federation:联邦:XMU', 'lead': ''})
    assert not owned({'kind': 'direct-ticket', 'name': ''},
                     {'ownerId': '', 'lead': ''})


def test_job_files_permissions(env):
    if os.name == 'nt':
        pytest.skip('POSIX 权限位')
    root, rec = _insertJob(env, 'job_000000000000a006')
    exec_job_store.append(root, rec, 'stdout', b'hello\n')
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700
    for path in exec_job_store.paths(root, rec['jobId'])[:2]:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, path


# ---------------------------------------------------------------- P1-1

def test_idempotency_conflict_409(env):
    first = _post(env, '/api/agent/exec/jobs',
                  {'command': 'echo ONE', 'idempotencyKey': 'k-diff'},
                  env['tokA'])
    assert first.status_code == 202
    conflict = _post(env, '/api/agent/exec/jobs',
                     {'command': 'echo TWO_DIFFERENT',
                      'idempotencyKey': 'k-diff'}, env['tokA'])
    assert conflict.status_code == 409
    assert conflict.get_json()['code'] == 'idempotency_conflict'
    retry = _post(env, '/api/agent/exec/jobs',
                  {'command': 'echo ONE', 'idempotencyKey': 'k-diff'},
                  env['tokA'])
    assert retry.status_code == 200
    assert retry.get_json()['jobId'] == first.get_json()['jobId']
    assert retry.get_json()['deduplicated'] is True


# ---------------------------------------------------------------- P1-2

def test_queue_full_and_queued_cancel(env, monkeypatch):
    monkeypatch.setattr(exec_job_store, 'MAX_QUEUED', 0)
    resp = _post(env, '/api/agent/exec/jobs', {'command': 'true'},
                 env['tokA'])
    assert resp.status_code == 429
    assert resp.get_json()['code'] == 'exec_queue_full'
    monkeypatch.setattr(exec_job_store, 'MAX_QUEUED', 64)
    # 取消 queued job：终态 cancelled，runner 捡到不执行且清 RUNTIME
    root, rec = _insertJob(env, 'job_000000000000a007', status='queued',
                           startedAt=None)
    exec_job_store.RUNTIME[rec['jobId']] = {
        'cancel': threading.Event(), 'root': root}
    resp = _post(env, '/api/agent/exec/jobs/%s/cancel' % rec['jobId'], {},
                 env['tokA'])
    assert resp.get_json()['status'] == 'cancelled'
    exec_job_runner.run(root, rec, 'local', None, 'true', ('', ''),
                        env['app'])
    assert rec['status'] == 'cancelled'
    assert rec['jobId'] not in exec_job_store.RUNTIME


def test_queue_wait_counts_toward_timeout(env, monkeypatch):
    monkeypatch.setattr(exec_job_store, 'SEMAPHORE',
                        threading.BoundedSemaphore(0))
    root, rec = _insertJob(env, 'job_000000000000a008', status='queued',
                           startedAt=None, timeoutSec=1)
    started = time.time()
    exec_job_runner.run(root, rec, 'local', None, 'sleep 9', ('', ''),
                        env['app'])
    assert time.time() - started < 5
    assert rec['status'] == 'timed_out' and rec['timedOut'] is True


def test_long_wait_busy_503(env, monkeypatch):
    monkeypatch.setattr(task_wait, 'LONG_WAIT_SEMAPHORE',
                        threading.BoundedSemaphore(0))
    # since=0 且无事件才真长等（since>lastSeq 现走 cursorReset 立即回）
    resp = _get(env, '/api/agent/leads/inbox/wait?since=0&timeout=5',
                env['tokA'])
    assert resp.status_code == 503
    assert resp.get_json()['code'] == 'long_wait_busy'
    jobId = _post(env, '/api/agent/exec/jobs', {'command': 'sleep 5'},
                  env['tokA']).get_json()['jobId']
    try:
        resp = _get(env, '/api/agent/exec/jobs/%s?wait=5' % jobId,
                    env['tokA'])
        assert resp.status_code == 503
        assert resp.get_json()['code'] == 'long_wait_busy'
    finally:
        _post(env, '/api/agent/exec/jobs/%s/cancel' % jobId, {},
              env['tokA'])


# ---------------------------------------------------------------- P1-3/4

def test_append_newlines_not_expanded_on_windows(env):
    # Neon 复审 bbe2253 新 P1：Windows os.open 无 O_BINARY 时文本模式把
    # \n 扩写 \r\n，stdoutBytes 与磁盘字节脱节、logs offset/tail 丢尾。
    root, rec = _insertJob(env, 'job_000000000000a00a')
    exec_job_store.append(root, rec, 'stdout', b'line1\nline2\nline3\n')
    path = exec_job_store.paths(root, rec['jobId'])[1]
    assert rec['stdoutBytes'] == 18
    assert os.path.getsize(path) == rec['stdoutBytes']
    with open(path, 'rb') as f:
        assert f.read() == b'line1\nline2\nline3\n'


def test_append_truncation_offset_tail_and_terminal_drop(env):
    root, rec = _insertJob(env, 'job_000000000000a00b')
    big = b'x' * (exec_job_store.MAX_OUTPUT_BYTES + 100)
    exec_job_store.append(root, rec, 'stdout', big)
    assert rec['stdoutBytes'] == exec_job_store.MAX_OUTPUT_BYTES
    assert rec['stdoutTruncated'] is True
    assert os.path.getsize(
        exec_job_store.paths(root, rec['jobId'])[1]) == rec['stdoutBytes']
    exec_job_store.finish(root, rec, 'succeeded', exitCode=0)
    exec_job_store.append(root, rec, 'stdout', b'late')   # 终态丢弃
    assert rec['stdoutBytes'] == exec_job_store.MAX_OUTPUT_BYTES
    tail = _get(env, '/api/agent/exec/jobs/%s/logs?tail=1&limit=10'
                % rec['jobId'], env['tokA']).get_json()
    assert tail['stdout'] == 'x' * 10
    assert tail['nextStdoutOffset'] == rec['stdoutBytes']
    assert tail['stdoutTruncated'] is True
    beyond = _get(env, '/api/agent/exec/jobs/%s/logs?offset=%d'
                  % (rec['jobId'], rec['stdoutBytes'] + 100),
                  env['tokA']).get_json()
    assert beyond['stdout'] == ''
    assert beyond['stdoutOffset'] == rec['stdoutBytes']


@pytest.mark.skipif(os.name == 'nt',
                    reason='Windows 无 os.killpg，走 killTree 分支')
def test_kill_local_poll_guards(monkeypatch):
    calls = []
    monkeypatch.setattr(exec_job_runner.os, 'killpg',
                        lambda pid, sig: calls.append(sig))

    class Dead:
        pid = 4242

        def poll(self):
            return 0
    exec_job_runner._killLocal(Dead())
    assert calls == []                       # 已退出不杀

    class Dying:
        pid = 4243

        def __init__(self):
            self.polls = 0

        def poll(self):
            self.polls += 1
            return None if self.polls == 1 else 0

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired('x', timeout)
    exec_job_runner._killLocal(Dying())
    assert len(calls) == 1                   # 只 SIGTERM，无 SIGKILL
