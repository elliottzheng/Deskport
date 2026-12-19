# -*- coding: utf-8 -*-
"""HostRepository：mtime 缓存语义与跨进程可见性。

背景: 主机 CRUD 走 web 进程, /api/ssh/ws 由 sessiond 进程处理, 两者是各自
的 HostRepository 实例。早期实现用一次性 loaded 标志, 导致 web 里新加的
主机对 sessiond 永远不可见 (要重启守护进程才好)。这里锁定 mtime 行为。
"""
import json
import threading
import time
from types import SimpleNamespace

import paramiko
import pytest

from modules import agent_tunnel, ssh_hosts
from modules.ssh_hosts import HostRepository


@pytest.fixture()
def repo(tmp_path):
    return HostRepository(path=str(tmp_path / 'ssh_hosts.json'))


def _read(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def test_missing_file_reads_as_empty(repo):
    assert repo.all() == []
    assert repo.find('nope') is None


def test_upsert_find_remove_roundtrip(repo, tmp_path):
    repo.upsert({'id': 'a', 'name': 'A'})
    repo.save()
    assert [h['id'] for h in _read(repo.filePath())['hosts']] == ['a']
    assert repo.find('a')['name'] == 'A'

    repo.remove('a')
    repo.save()
    assert _read(repo.filePath())['hosts'] == []
    assert repo.find('a') is None


def test_external_write_is_visible(repo):
    """另一进程改文件后, 本实例下次读取必须看得到 (mtime 缓存而非一次性加载)。"""
    repo.upsert({'id': 'a', 'name': 'A'})
    repo.save()

    # 模拟另一个进程直接改文件
    with open(repo.filePath(), 'w', encoding='utf-8') as f:
        json.dump({'hosts': [{'id': 'a', 'name': 'A'}, {'id': 'b', 'name': 'B'}]}, f)

    assert repo.find('b') is not None, '外部新增的主机应可见'
    assert len(repo.all()) == 2


def test_corrupt_file_keeps_last_known(repo):
    """文件损坏时保留上次已知内容, 不清空 (与 federation 的 stale 策略一致)。"""
    repo.upsert({'id': 'a', 'name': 'A'})
    repo.save()
    with open(repo.filePath(), 'w', encoding='utf-8') as f:
        f.write('{ not json')
    assert repo.find('a') is not None


def test_save_records_mtime_so_no_redundant_read(repo):
    repo.upsert({'id': 'a', 'name': 'A'})
    repo.save()
    before = repo.mtime
    assert before is not None
    # 未改动文件时 load() 不应改变已记录的 mtime
    repo.load()
    assert repo.mtime == before


def test_concurrent_upsert_remove_keeps_file_valid(repo):
    import threading
    errors = []

    def worker(n):
        try:
            for i in range(20):
                repo.upsert({'id': 'w%d-%d' % (n, i), 'name': 'w'})
                repo.save()
                repo.remove('w%d-%d' % (n, i))
                repo.save()
        except Exception as e:      # pragma: no cover - 仅用于暴露竞态
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert _read(repo.filePath())['hosts'] == []


HOST = {'id': 'h1', 'name': 'x', 'host': '10.0.0.1', 'port': 22, 'user': 'u'}


class _Key:
    def get_fingerprint(self):
        return b'fingerprint'


class _Transport:
    def __init__(self, state, failures):
        self.state = state
        self.failures = failures
        self.active = True
        self.closed = False

    def start_client(self, timeout):
        self.state['active'] += 1
        self.state['maxActive'] = max(self.state['maxActive'], self.state['active'])
        try:
            if self.state.get('onStart'):
                self.state['onStart']()
            if self.failures:
                failure = self.failures.pop(0)
                if failure is not None:
                    raise failure
        finally:
            self.state['active'] -= 1

    def get_remote_server_key(self):
        return _Key()

    def auth_password(self, user, password):
        if self.state.get('authError'):
            raise self.state['authError']

    def set_keepalive(self, interval):
        pass

    def is_active(self):
        return self.active

    def close(self):
        self.active = False
        self.closed = True


class _Client:
    def __init__(self, state):
        self.state = state
        self._transport = None
        self.closed = False

    def set_missing_host_key_policy(self, policy):
        pass

    def get_transport(self):
        return self._transport

    def close(self):
        self.closed = True
        if self._transport is not None:
            self._transport.close()


def _installConnections(monkeypatch, failures=(), authError=None):
    state = {'active': 0, 'maxActive': 0, 'authError': authError,
             'failures': list(failures)}
    transports, clients = [], []

    def makeTransport(addr):
        transport = _Transport(state, state['failures'])
        transports.append(transport)
        return transport

    def makeClient():
        client = _Client(state)
        clients.append(client)
        return client
    monkeypatch.setattr(ssh_hosts.paramiko, 'Transport', makeTransport)
    monkeypatch.setattr(ssh_hosts.paramiko, 'SSHClient', makeClient)
    monkeypatch.setattr(ssh_hosts, 'registry', ssh_hosts.ConnectionRegistry())
    monkeypatch.setattr(ssh_hosts, '_fingerprint', lambda key: 'SHA256:known')
    monkeypatch.setattr(ssh_hosts, '_knownFingerprint', lambda host, port: 'SHA256:known')
    return SimpleNamespace(state=state, transports=transports, clients=clients)


def test_banner_error_retries_then_succeeds(monkeypatch):
    env = _installConnections(monkeypatch, [paramiko.SSHException(
        'Error reading SSH protocol banner'), None])
    sleeps = []
    monkeypatch.setattr(ssh_hosts.time, 'sleep', lambda sec: sleeps.append(sec))
    client = ssh_hosts.getConnection(HOST)
    assert len(env.transports) == 2
    assert env.transports[0].closed and client is env.clients[0]
    assert ssh_hosts.registry.get('h1') is client
    assert sleeps == [0.2]


def test_banner_retry_limit_closes_every_failed_transport(monkeypatch):
    env = _installConnections(monkeypatch, [paramiko.SSHException(
        'Error reading SSH protocol banner') for _ in range(3)])
    sleeps = []
    monkeypatch.setattr(ssh_hosts.time, 'sleep', lambda sec: sleeps.append(sec))
    with pytest.raises(paramiko.SSHException):
        ssh_hosts.getConnection(HOST)
    assert len(env.transports) == 3 and all(t.closed for t in env.transports)
    assert sleeps == [0.2, 0.4]


def test_auth_failure_is_not_retried(monkeypatch):
    env = _installConnections(monkeypatch, authError=paramiko.AuthenticationException('bad'))
    sleeps = []
    monkeypatch.setattr(ssh_hosts.time, 'sleep', lambda sec: sleeps.append(sec))
    with pytest.raises(paramiko.AuthenticationException):
        ssh_hosts.getConnection(HOST)
    assert len(env.transports) == 1 and sleeps == []


def test_host_key_change_is_not_retried(monkeypatch):
    env = _installConnections(monkeypatch)
    monkeypatch.setattr(ssh_hosts, '_knownFingerprint', lambda host, port: 'SHA256:other')
    with pytest.raises(ssh_hosts.HostKeyChangedError):
        ssh_hosts.getConnection(HOST)
    assert len(env.transports) == 1 and env.transports[0].closed


def test_same_host_connection_attempts_are_serialized(monkeypatch):
    env = _installConnections(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    env.state['onStart'] = lambda: (entered.set(), release.wait(2))
    errors = []

    def connect():
        try:
            ssh_hosts.getConnection(HOST)
        except Exception as exc:
            errors.append(exc)
    first = threading.Thread(target=connect)
    first.start()
    assert entered.wait(1)
    second = threading.Thread(target=connect)
    second.start()
    time.sleep(0.05)
    assert env.state['active'] == 1
    release.set()
    first.join(2)
    second.join(2)
    assert not errors and env.state['maxActive'] == 1
    assert len(env.transports) == 1


class _ScriptHandle:
    def __init__(self, files, written, path):
        self.files, self.written, self.path, self.buf = files, written, path, bytearray()

    def __enter__(self):
        return self

    def write(self, data):
        self.buf.extend(data)

    def __exit__(self, *args):
        self.files[self.path] = bytes(self.buf)
        self.written[self.path] = bytes(self.buf)


class _ScriptSftp:
    def __init__(self):
        self.files, self.written, self.modes = {}, {}, []
        self.closed = False

    def normalize(self, path):
        return '/home/test'

    def open(self, path, mode):
        assert mode == 'wx'
        return _ScriptHandle(self.files, self.written, path)

    def chmod(self, path, mode):
        self.modes.append((path, mode))

    def remove(self, path):
        self.files.pop(path, None)

    def close(self):
        self.closed = True


class _Channel:
    def __init__(self, out=b'', err=b'', code=0, hang=False):
        self.out, self.err, self.code, self.hang = bytearray(out), bytearray(err), code, hang
        self.command = ''
        self.closed = False

    def settimeout(self, timeout):
        pass

    def exec_command(self, command):
        self.command = command

    def shutdown_write(self):
        pass

    def recv_ready(self):
        return bool(self.out)

    def recv(self, size):
        chunk = bytes(self.out[:size])
        del self.out[:size]
        return chunk

    def recv_stderr_ready(self):
        return bool(self.err)

    def recv_stderr(self, size):
        chunk = bytes(self.err[:size])
        del self.err[:size]
        return chunk

    def exit_status_ready(self):
        return not self.hang and not self.out and not self.err

    def recv_exit_status(self):
        return self.code

    def close(self):
        self.closed = True


def _installScriptClient(monkeypatch, channel):
    sftp = _ScriptSftp()
    transport = SimpleNamespace(open_session=lambda timeout: channel, is_active=lambda: True)
    client = SimpleNamespace(open_sftp=lambda: sftp, get_transport=lambda: transport,
                              close=lambda: None)
    monkeypatch.setattr(agent_tunnel.hosts, 'getConnection', lambda entry: client)
    return sftp


def test_remote_script_upload_execute_and_cleanup(monkeypatch):
    channel = _Channel(b'__PID__4321\nscript-ok', b'script-err', 7)
    sftp = _installScriptClient(monkeypatch, channel)
    raw = b'echo SECRET-SCRIPT-BODY\nprintf "%s" "$1"'
    result = agent_tunnel.execScriptOnHost(HOST, raw, 'bash', ['a b'], 5, '/work')
    assert result['exit'] == 7 and result['out'] == b'script-ok'
    assert result['err'] == b'script-err' and result['pid'] == 4321
    assert len(sftp.written) == 1 and next(iter(sftp.written.values())) == raw
    assert sftp.files == {} and sftp.closed and sftp.modes[0][1] == 0o600
    assert 'SECRET-SCRIPT-BODY' not in channel.command
    match = __import__('re').search(
        r'printf %s ([A-Za-z0-9+/=]+) \| base64 -d', channel.command)
    inner = __import__('base64').b64decode(match.group(1)).decode()
    assert inner.startswith('bash ') and "'a b'" in inner
    assert '.deskport-script-' in inner


def test_remote_powershell_script_uses_bom_and_encoded_wrapper(monkeypatch):
    channel = _Channel(b'ps-ok')
    sftp = _installScriptClient(monkeypatch, channel)
    raw = 'Write-Output "中文"'.encode('utf-8')
    result = agent_tunnel.execScriptOnHost(HOST, raw, 'powershell', ['ok'], 5)
    assert result['exit'] == 0
    uploaded = next(iter(sftp.written.values()))
    assert uploaded == b'\xef\xbb\xbf' + raw
    assert 'powershell.exe' in channel.command and '-EncodedCommand ' in channel.command
    encoded = channel.command.split('-EncodedCommand ', 1)[1]
    wrapper = __import__('base64').b64decode(encoded).decode('utf-16-le')
    assert '中文' not in wrapper and '.deskport-script-' in wrapper


def test_remote_script_cleanup_on_exec_failure(monkeypatch):
    class FailingChannel(_Channel):
        def exec_command(self, command):
            raise paramiko.SSHException('exec failed')
    sftp = _installScriptClient(monkeypatch, FailingChannel())
    with pytest.raises(paramiko.SSHException):
        agent_tunnel.execScriptOnHost(HOST, b'echo x', 'bash', [], 5)
    assert sftp.files == {} and sftp.closed


def test_remote_script_timeout_preserves_contract(monkeypatch):
    channel = _Channel(b'__PID__99\npartial', hang=True)
    _installScriptClient(monkeypatch, channel)
    killed = []
    monkeypatch.setattr(agent_tunnel, '_killRemoteGroup',
                        lambda transport, pid, windows=False: killed.append((pid, windows)))
    result = agent_tunnel.execScriptOnHost(HOST, b'sleep 9', 'bash', [], 0.01)
    assert result['exit'] is None and result['timedOut'] and result['reason'] == 'timeout'
    assert result['out'] == b'partial' and killed == [(99, False)]
