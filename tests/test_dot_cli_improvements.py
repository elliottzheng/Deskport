# -*- coding: utf-8 -*-
"""Dot CLI 改进三点回归：①exec job 稳定 job_id ②inbox 原生事件
③统一 versioned JSON envelope + peer 附件 sha256/size 核查。"""
import base64
import hashlib
import json
import os
import threading
import time

import pytest

import config as configMod
from modules import (events as eventsMod, exec_job_runner, exec_job_store,
                     lead_webhook, leads_inbox)

PASSWORD = 'test-password-123'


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

    def newToken(name):
        resp = client.post('/api/settings/agent-tokens',
                           data=json.dumps({'name': name}),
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
    return {'app': app, 'tokA': tokA, 'tokB': tokB, 'tmp': tmp_path,
            'leadA': register('甲主管', tokA),
            'leadB': register('乙主管', tokB)}


def _post(env, path, body, token):
    return env['app'].test_client().post(
        path, data=json.dumps(body), content_type='application/json',
        headers={'X-Agent-Token': token})


def _get(env, path, token):
    return env['app'].test_client().get(path, headers={'X-Agent-Token': token})


def _job(env, command, token=None, **kw):
    resp = _post(env, '/api/agent/exec/jobs',
                 dict(command=command, node='local', **kw),
                 token or env['tokA'])
    assert resp.status_code == 202, resp.get_json()
    return resp.get_json()['jobId']


def _waitJob(env, jobId, token=None, wait=10):
    resp = _get(env, '/api/agent/exec/jobs/%s?wait=%d' % (jobId, wait),
                token or env['tokA'])
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


# ---------------------------------------------------------------- ① job

def test_job_success_logs_and_fields(env):
    jobId = _job(env, "printf 'hello\\n'; printf 'warn\\n' >&2")
    body = _waitJob(env, jobId)
    assert body['status'] == 'succeeded' and body['exitCode'] == 0
    assert body['error'] is None and body['httpStatus'] is None
    assert body['timedOut'] is False and body['waitTimedOut'] is False
    logs = _get(env, '/api/agent/exec/jobs/%s/logs' % jobId,
                env['tokA']).get_json()
    assert logs['stdout'] == 'hello\n' and logs['stderr'] == 'warn\n'
    assert logs['nextStdoutOffset'] == 6 and logs['stdoutBytes'] == 6
    tail = _get(env, '/api/agent/exec/jobs/%s/logs?offset=3' % jobId,
                env['tokA']).get_json()
    assert tail['stdout'] == 'lo\n' and tail['stdoutOffset'] == 3


def test_job_failed_exit_code_separate_from_error(env):
    body = _waitJob(env, _job(env, 'exit 3'))
    assert body['status'] == 'failed' and body['exitCode'] == 3
    assert body['error'] is None          # 命令失败不是传输错误


def test_job_timed_out_is_not_failed(env):
    started = time.time()
    body = _waitJob(env, _job(env, 'sleep 30', timeoutSec=1))
    assert time.time() - started < 10     # 真击杀，不等 sleep 跑完
    assert body['status'] == 'timed_out' and body['timedOut'] is True
    assert body['exitCode'] is None and body['error'] is None


def test_job_cancel_running_and_idempotent(env):
    jobId = _job(env, 'sleep 30')
    time.sleep(0.3)
    resp = _post(env, '/api/agent/exec/jobs/%s/cancel' % jobId, {},
                 env['tokA'])
    assert resp.get_json()['status'] == 'cancelled'
    again = _post(env, '/api/agent/exec/jobs/%s/cancel' % jobId, {},
                  env['tokA']).get_json()
    assert again['status'] == 'cancelled' and again['alreadyTerminal'] is True
    assert _waitJob(env, jobId)['status'] == 'cancelled'   # 不被回程覆盖
    doneId = _job(env, 'true')
    assert _waitJob(env, doneId)['status'] == 'succeeded'
    cancelDone = _post(env, '/api/agent/exec/jobs/%s/cancel' % doneId, {},
                       env['tokA']).get_json()
    assert cancelDone['status'] == 'succeeded'             # 终态不改写
    assert cancelDone['alreadyTerminal'] is True


def test_job_wait_timeout_is_not_failure(env):
    jobId = _job(env, 'sleep 2')
    body = _get(env, '/api/agent/exec/jobs/%s?wait=1' % jobId,
                env['tokA']).get_json()
    assert body['waitTimedOut'] is True
    assert body['status'] in ('queued', 'running') and body['error'] is None
    assert _waitJob(env, jobId)['status'] == 'succeeded'


def test_job_idempotency_and_owner_isolation(env):
    first = _post(env, '/api/agent/exec/jobs',
                  {'command': 'true', 'idempotencyKey': 'k1'},
                  env['tokA']).get_json()
    retry = _post(env, '/api/agent/exec/jobs',
                  {'command': 'true', 'idempotencyKey': 'k1'}, env['tokA'])
    assert retry.status_code == 200
    assert retry.get_json()['jobId'] == first['jobId']
    assert retry.get_json()['deduplicated'] is True
    other = _post(env, '/api/agent/exec/jobs',
                  {'command': 'true', 'idempotencyKey': 'k1'},
                  env['tokB']).get_json()
    assert other['jobId'] != first['jobId']     # 幂等键按令牌隔离
    assert _get(env, '/api/agent/exec/jobs/' + first['jobId'],
                env['tokB']).status_code == 403
    assert _post(env, '/api/agent/exec/jobs/%s/cancel' % first['jobId'], {},
                 env['tokB']).status_code == 403
    mine = _get(env, '/api/agent/exec/jobs', env['tokA']).get_json()
    assert first['jobId'] in [j['jobId'] for j in mine['jobs']]
    assert other['jobId'] not in [j['jobId'] for j in mine['jobs']]


def test_job_create_validation(env):
    assert _post(env, '/api/agent/exec/jobs', {'command': 'true',
                 'node': 'no-such-node'}, env['tokA']).status_code == 404
    assert _post(env, '/api/agent/exec/jobs', {'scriptB64': 'eA=='},
                 env['tokA']).status_code == 400
    assert _post(env, '/api/agent/exec/jobs', {'command': 'true',
                 'timeoutSec': 86401}, env['tokA']).status_code == 400
    assert _post(env, '/api/agent/exec/jobs', {'command': ''},
                 env['tokA']).status_code == 400
    assert env['app'].test_client().post(
        '/api/agent/exec/jobs', data='{}',
        content_type='application/json').status_code == 401
    assert _get(env, '/api/agent/exec/jobs/job_0000000000000000',
                env['tokA']).status_code == 404


def test_job_cwd_error_field(env):
    body = _waitJob(env, _job(env, 'true', cwd='/no/such/dir-xyz'))
    assert body['status'] == 'error' and body['exitCode'] is None
    assert body['error']['code'] == 'cwd_not_found'


def test_job_interrupted_after_restart(env):
    root = exec_job_store.root()
    os.makedirs(root, exist_ok=True)
    rec = {'jobId': 'job_0123456789abcdef', 'status': 'running',
           'node': 'local', 'owner': '甲', 'lead': env['leadA']['id'],
           'createdAt': 1,
           'exitCode': None, 'error': None}
    with open(os.path.join(root, rec['jobId'] + '.json'), 'w') as f:
        json.dump(rec, f)
    exec_job_store.REGISTRIES.pop(root, None)   # 模拟进程重启重加载
    body = _get(env, '/api/agent/exec/jobs/' + rec['jobId'],
                env['tokA']).get_json()
    assert body['status'] == 'error'
    assert body['error']['code'] == 'interrupted'


def test_job_federation_http_error_separate(env, monkeypatch):
    from flask import jsonify
    from modules import agent_api
    monkeypatch.setattr(agent_api, 'agentExec', lambda: (
        jsonify({'error': 'member offline', 'code': 'member_down'}), 502))
    root = exec_job_store.root()
    rec = {'jobId': 'job_fed000000000001', 'status': 'running',
           'node': 'XMU', 'cwd': '', 'timeoutSec': 30, 'createdAt': time.time(),
           'startedAt': time.time(), 'stdoutBytes': 0, 'stderrBytes': 0,
           'stdoutTruncated': False, 'stderrTruncated': False}
    exec_job_runner._federation(root, rec, 'true', 'tok', env['app'],
                                threading.Event())
    assert rec['status'] == 'error' and rec['exitCode'] is None
    assert rec['httpStatus'] == 502
    assert rec['error'] == {'code': 'member_down', 'message': 'member offline'}


def test_job_ssh_runner_strips_pid_marker(env, monkeypatch):
    class Channel:
        def settimeout(self, t):
            pass

        def exec_command(self, cmd):
            pass

        def shutdown_write(self):
            pass

        def recv_ready(self):
            return not getattr(self, '_sent', False)

        def recv(self, n):
            self._sent = True
            return b'__PID__4242\nhello\n'

        def recv_stderr_ready(self):
            return False

        def exit_status_ready(self):
            return getattr(self, '_sent', False)

        def recv_exit_status(self):
            return 0

        def close(self):
            pass

    class Transport:
        def open_session(self, timeout=10):
            return Channel()

    class Client:
        def get_transport(self):
            return Transport()
    monkeypatch.setattr(exec_job_runner.hosts, 'getConnection',
                        lambda entry: Client())
    root = exec_job_store.root()
    rec = {'jobId': 'job_ssh000000000001', 'status': 'running',
           'node': 'h1', 'cwd': '', 'timeoutSec': 30,
           'createdAt': time.time(), 'startedAt': time.time(),
           'stdoutBytes': 0, 'stderrBytes': 0,
           'stdoutTruncated': False, 'stderrTruncated': False}
    exec_job_runner._ssh(root, rec, {'name': 'h1'}, 'true',
                         threading.Event())
    assert rec['status'] == 'succeeded' and rec['pid'] == 4242
    with open(exec_job_store.paths(root, rec['jobId'])[1], 'rb') as f:
        assert f.read() == b'hello\n'      # __PID__ 标记不进日志


# ---------------------------------------------------------------- ② inbox

def test_inbox_wait_events_idempotent_id(env):
    leadId = env['leadA']['id']
    seq = leads_inbox.append(leadId, 'up', 'notice', '第一条')
    body = _get(env, '/api/agent/leads/inbox/wait?since=0&timeout=0',
                env['tokA']).get_json()
    assert body['timedOut'] is False and body['cursor'] == seq
    event = body['events'][-1]
    assert event['event_id'] == event['eventId'] == '%s:%d' % (leadId, seq)
    again = _get(env, '/api/agent/leads/inbox/wait?after=0&timeout=0',
                 env['tokA']).get_json()
    assert again['events'][-1]['event_id'] == event['event_id']  # 重读恒定
    inbox = _get(env, '/api/agent/leads/inbox?after=0',
                 env['tokA']).get_json()
    assert inbox['entries'][-1]['event_id'] == event['event_id']
    empty = _get(env, '/api/agent/leads/inbox/wait?since=%d&timeout=1' % seq,
                 env['tokA']).get_json()
    assert empty['events'] == [] and empty['timedOut'] is True
    assert empty['cursor'] == seq          # 到期不是错误，游标原样


def test_inbox_wait_wakes_on_new_entry(env):
    leadId = env['leadA']['id']
    seq = leads_inbox.append(leadId, 'up', 'notice', '旧')
    threading.Timer(0.3, lambda: leads_inbox.append(
        leadId, 'up', 'peer', '新消息')).start()
    started = time.time()
    body = _get(env, '/api/agent/leads/inbox/wait?since=%d&timeout=10' % seq,
                env['tokA']).get_json()
    assert time.time() - started < 5
    assert [e['text'] for e in body['events']] == ['新消息']


def test_webhook_payload_event_id_stable_across_retry(env):
    bodies, headersSeen = [], []

    def fakePost(parsed, ip, body, headers):
        bodies.append(json.loads(body))
        headersSeen.append(headers)
        return 500 if len(bodies) == 1 else 200
    hook = {'url': 'https://example.com/hook', 'secret': 's' * 20,
            'kinds': [], 'includeText': False}
    entry = {'seq': 7, 'kind': 'peer', 'at': 1.0, 'text': 'hi',
             'eventId': 'leadX:7'}
    ok, _detail = lead_webhook.deliver('leadX', entry, hook=hook,
                                       _post=fakePost, _sleep=lambda s: None)
    assert ok and len(bodies) == 2        # 500 后重试
    assert bodies[0]['event_id'] == bodies[1]['event_id'] == 'leadX:7'
    assert bodies[0]['eventId'] == 'leadX:7'
    assert headersSeen[0]['X-Deskport-Event-Id'] == 'leadX:7'
    assert headersSeen[0]['X-Deskport-Signature'].startswith('t=')


def test_peer_attachment_sha256_size_everywhere(env):
    data = b'attachment-bytes'
    digest = hashlib.sha256(data).hexdigest()
    resp = _post(env, '/api/agent/message', {
        'to': '乙主管', 'text': '带附件',
        'attachments': [{'name': 'a.bin',
                         'contentType': 'application/octet-stream',
                         'dataBase64': base64.b64encode(data).decode()}]},
        env['tokA'])
    assert resp.status_code == 202, resp.get_json()
    att = resp.get_json()['attachments'][0]
    assert att['sha256'] == digest and att['size'] == len(data)
    seq = resp.get_json()['seq']
    wait = _get(env, '/api/agent/leads/inbox/wait?since=0&timeout=0',
                env['tokB']).get_json()
    entry = [e for e in wait['events'] if e['seq'] == seq][0]
    assert entry['attachments'][0]['sha256'] == digest
    assert entry['attachments'][0]['size'] == len(data)
    dl = _get(env, '/api/agent/leads/inbox/%d/attachments/0' % seq,
              env['tokB'])
    assert dl.data == data
    assert dl.headers['X-Deskport-Attachment-Sha256'] == digest
    assert dl.headers['X-Deskport-Attachment-Size'] == str(len(data))


