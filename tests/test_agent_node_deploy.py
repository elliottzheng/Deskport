# -*- coding: utf-8 -*-
"""SSH 一键部署：假 SSH/SFTP/node health 覆盖成功、回退与失败语义。"""
import io
import json
from types import SimpleNamespace

import pytest

import config
from modules import agent_node_deploy as deploy
from test_settings_agent_nodes import HOST, cfgfile as _cfgfile, client as _client

cfgfile = _cfgfile
client = _client


class FakeFile(io.BytesIO):
    def __init__(self, sftp, path, mode):
        super().__init__(sftp.files.get(path, b'') if 'r' in mode else b'')
        self.sftp, self.path, self.mode = sftp, path, mode

    def close(self):
        if not self.closed and 'w' in self.mode:
            self.sftp.files[self.path] = self.getvalue()
        super().close()


class FakeSftp:
    def __init__(self, remote):
        self.remote = remote
        self.files = remote.setdefault('files', {})
        self.dirs = {'/home', '/home/alice'}
        self.modes = {}

    def stat(self, path):
        if path not in self.files and path not in self.dirs:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_mode=0o600, st_size=len(self.files.get(path, b'')))

    def mkdir(self, path):
        self.dirs.add(path)

    def open(self, path, mode='r'):
        if 'r' in mode and path not in self.files:
            raise FileNotFoundError(path)
        return FakeFile(self, path, mode)

    def chmod(self, path, mode):
        self.modes[path] = mode

    def posix_rename(self, old, new):
        self.files[new] = self.files.pop(old)
        self.modes[new] = self.modes.get(old, 0o600)

    def remove(self, path):
        self.files.pop(path, None)

    def close(self):
        pass


class FakeStdout(io.BytesIO):
    def __init__(self, value, code):
        super().__init__(value.encode('utf-8'))
        self.code = code
        self.channel = self

    def recv_exit_status(self):
        return self.code


class FakeClient:
    def __init__(self, remote):
        self.remote = remote
        self.sftp = FakeSftp(remote)
        self.commands = []

    def exec_command(self, command, timeout=60):
        self.commands.append(command)
        remote = self.remote
        out, code = '', 0
        if "printf 'user=" in command:
            out = ('user=alice\nhome=/home/alice\nos=%s\npython=/usr/bin/python3\n'
                   'version=3.13\nhostname=linux-node\ncurl=/usr/bin/curl\n'
                   'systemd=%s\nsudo=%s\nkimi=%s\n') % (
                       remote.get('os', 'Linux'), remote.get('systemd', 'yes'),
                       remote.get('sudo', 'root'), remote.get('kimi', '/usr/bin/kimi'))
        elif command.startswith('if [ -x'):
            out = remote.get('kimi', '')
        elif 'install.sh' in command:
            remote['kimi'] = '/home/alice/.kimi-code/bin/kimi'
        elif 'for i in $(seq 1' in command:
            code = 0 if remote.get('remoteHealth', True) else 1
            if code:
                out = 'node health timeout'
        self.remote['sftp'] = self.sftp
        return io.BytesIO(), FakeStdout(out, code), FakeStdout('' if not code else out, code)

    def open_sftp(self):
        return self.sftp


@pytest.fixture(autouse=True)
def clean_jobs():
    deploy._jobs.clear()
    deploy._activeHosts.clear()
    yield
    deploy._jobs.clear()
    deploy._activeHosts.clear()


@pytest.fixture()
def remote(monkeypatch):
    state = {'files': {}, 'os': 'Linux', 'systemd': 'yes', 'sudo': 'root',
             'kimi': '/usr/bin/kimi', 'remoteHealth': True}
    fake = FakeClient(state)
    monkeypatch.setattr(deploy.ssh_hosts, 'findHost', lambda hostId: HOST if hostId == 'h1' else None)
    monkeypatch.setattr(deploy.ssh_hosts, 'getConnection', lambda host: fake)
    return state, fake


def make_job():
    job = {'state': 'running', 'nodeName': '', 'error': None,
           'steps': [{'name': n, 'state': 'pending', 'message': ''} for n in deploy.STEPS],
           'secrets': []}
    deploy._jobs['job1'] = job
    deploy._activeHosts['h1'] = 'job1'
    return job


def run(remote, **changes):
    state, fake = remote
    opts = {'name': 'linux-node', 'port': 8622, 'syncKimiConfig': False,
            'installKimi': True}
    opts.update(changes)
    job = make_job()
    deploy._runJob('job1', 'h1', opts)
    return job, state, fake


def test_success_reuses_token_and_registers_systemd(remote, cfgfile, monkeypatch):
    token = 'existing-token-' + 'x' * 30
    remote[0]['files']['/home/alice/.deskport-agent-node/token'] = (token + '\n').encode()
    calls = []

    def healthy(node, method, path, timeout=30, retry=True):
        calls.append(node)
        return 200, {'models': ['m1', 'm2'], 'defaultModel': 'm1'}

    monkeypatch.setattr(deploy.agent_nodes, 'nodeRequest', healthy)
    job, state, fake = run(remote)
    assert job['state'] == 'ok', job['error']
    assert all(s['state'] == 'ok' for s in job['steps'])
    assert not any('install.sh' in c for c in fake.commands)
    assert any('systemctl enable --now' in c for c in fake.commands)
    assert '/home/alice/deskport-agent-node/agent_node.py' in state['sftp'].files
    nodes = config.getAgentNodes()
    assert len(nodes) == 1 and nodes[0]['token'] == token
    assert nodes[0]['models'] == ['m1', 'm2'] and nodes[0]['via'] == ''
    assert calls[0]['token'] == token
    raw = json.dumps(deploy._public(job))
    assert token not in raw


def test_install_sync_strips_hooks_and_falls_back_to_tunnel(remote, cfgfile, monkeypatch, tmp_path):
    state, fake = remote
    state.update(kimi='', systemd='no', sudo='no')
    home = tmp_path / 'home'
    (home / '.kimi-code').mkdir(parents=True)
    raw = (b'default_model = "m1"\n'
           b'[providers.demo]\napi_key = "secret-config-value"\n'
           b'[[hooks]]\ncommand = "powershell.exe -NoProfile"\n')
    (home / '.kimi-code' / 'config.toml').write_bytes(raw)
    monkeypatch.setattr(deploy.os.path, 'expanduser', lambda p: str(home) if p == '~' else p)
    calls = []

    def health(node, method, path, timeout=30, retry=True):
        calls.append(node)
        if not node.get('via'):
            raise OSError('direct failed')
        return 200, {'models': ['m1'], 'defaultModel': 'm1'}

    monkeypatch.setattr(deploy.agent_nodes, 'nodeRequest', health)
    job, state, fake = run(remote, syncKimiConfig=True, installKimi=True)
    assert job['state'] == 'ok', job['error']
    assert any('install.sh' in c for c in fake.commands)
    assert any('crontab' in c and 'setsid nohup' in c for c in fake.commands)
    assert calls[0]['via'] == '' and calls[1]['via'] == 'h1'
    cleaned = state['sftp'].files['/home/alice/.kimi-code/config.toml']
    assert b'hooks' not in cleaned and b'providers' in cleaned and b'default_model' in cleaned
    token = state['sftp'].files['/home/alice/.deskport-agent-node/token'].decode().strip()
    assert len(token) == 48 and state['sftp'].modes['/home/alice/.kimi-code/config.toml'] == 0o600
    assert config.getAgentNodes()[0]['via'] == 'h1'
    assert token not in json.dumps(deploy._public(job))


def test_health_failure_does_not_write_config(remote, cfgfile, monkeypatch):
    monkeypatch.setattr(deploy.agent_nodes, 'nodeRequest',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('unreachable')))
    job, state, fake = run(remote)
    assert job['state'] == 'failed'
    assert next(s for s in job['steps'] if s['name'] == '登记执行点')['state'] == 'failed'
    assert config.getAgentNodes() == []


def test_remote_health_failure_does_not_write_config(remote, cfgfile, monkeypatch):
    remote[0]['remoteHealth'] = False
    job, state, fake = run(remote)
    assert job['state'] == 'failed'
    assert next(s for s in job['steps'] if s['name'] == '启动服务')['state'] == 'failed'
    assert config.getAgentNodes() == []


def test_non_linux_and_ssh_failure_are_clear(remote, cfgfile, monkeypatch):
    remote[0]['os'] = 'Darwin'
    job, state, fake = run(remote)
    assert job['state'] == 'failed' and '只支持 Linux' in job['error']
    assert state['sftp'].files == {}

    deploy._jobs.clear()
    deploy._activeHosts.clear()

    def fail(host):
        raise OSError('ssh refused')

    monkeypatch.setattr(deploy.ssh_hosts, 'getConnection', fail)
    job, state, fake = run(remote)
    assert job['state'] == 'failed' and 'ssh refused' in job['error']


def test_duplicate_host_job_returns_409(client, cfgfile, remote, monkeypatch):
    class DummyThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(deploy.threading, 'Thread', DummyThread)
    first = client.post('/api/settings/agent-nodes/deploy', json={'hostId': 'h1'})
    second = client.post('/api/settings/agent-nodes/deploy', json={'hostId': 'h1'})
    assert first.status_code == 202 and second.status_code == 409
    assert client.get('/api/settings/agent-nodes/deploy/missing').status_code == 404


def test_error_redacts_generated_token(remote, cfgfile, monkeypatch):
    def health(*args, **kwargs):
        token = remote[1].sftp.files['/home/alice/.deskport-agent-node/token'].decode().strip()
        raise OSError('bad token ' + token)

    monkeypatch.setattr(deploy.agent_nodes, 'nodeRequest', health)
    job, state, fake = run(remote)
    token = state['sftp'].files['/home/alice/.deskport-agent-node/token'].decode().strip()
    assert job['state'] == 'failed'
    assert token not in job['error'] and token not in json.dumps(deploy._public(job))
    assert '<redacted:' in job['error']

def test_job_limit_evicts_oldest_completed_and_accepts_twenty_first(client, cfgfile, remote, monkeypatch):
    class DummyThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(deploy.threading, 'Thread', DummyThread)
    for index in range(deploy.MAX_JOBS):
        deploy._jobs['old-%d' % index] = {
            'state': 'ok', 'nodeName': 'n%d' % index, 'error': None,
            'steps': [], 'secrets': [],
        }
    response = client.post('/api/settings/agent-nodes/deploy', json={'hostId': 'h1'})
    assert response.status_code == 202, response.get_data(as_text=True)
    assert len(deploy._jobs) == deploy.MAX_JOBS
    assert 'old-0' not in deploy._jobs and 'old-1' in deploy._jobs
    jobId = response.get_json()['jobId']
    assert deploy._jobs[jobId]['state'] == 'running'
    assert client.get('/api/settings/agent-nodes/deploy/' + jobId).status_code == 200


def test_redeploy_preserves_manual_node_fields(remote, cfgfile, monkeypatch):
    token = 'redeploy-token-' + 'z' * 30
    remote[0]['files']['/home/alice/.deskport-agent-node/token'] = (token + '\n').encode()
    config.setAgentNodes([{
        'name': 'linux-node', 'url': 'http://10.0.0.8:8622', 'token': 'old-token',
        'via': '', 'remote': '', 'models': ['manual-model'], 'model': 'manual-model',
        'maxRunning': 7,
    }])
    monkeypatch.setattr(deploy.agent_nodes, 'nodeRequest',
                        lambda *a, **k: (200, {'models': ['health-model'],
                                               'defaultModel': 'health-model'}))
    job, state, fake = run(remote)
    assert job['state'] == 'ok', job['error']
    node = config.getAgentNodes()[0]
    assert node['token'] == token
    assert node['maxRunning'] == 7
    assert node['models'] == ['manual-model']
    assert node['model'] == 'manual-model'
