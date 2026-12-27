# -*- coding: utf-8 -*-
"""Neon 审 e84a8c5 整改回归（下）：P0-3 SSH Windows/联邦 shell/头名、
P1-4 联邦取消标识、P1-5/6 CLI 附件核查与混跑 legacy。上半（权限门/
归属/幂等/排队/日志）见 test_dot_cli_neon_e84a8c5.py，env 夹具共用。"""
import hashlib
import importlib.util
import io
import json
import os
import threading

from modules import exec_job_runner, exec_job_store
from test_dot_cli_neon_e84a8c5 import _insertJob, _post, env  # noqa: F401

spec = importlib.util.spec_from_file_location(
    'deskport_cli_neon', os.path.join(os.path.dirname(__file__), '..',
                                      'sdk', 'deskport_cli.py'))
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


class _Channel:
    def __init__(self, chunks=(), exit_ready=True):
        self.chunks = list(chunks)
        self.exit_ready = exit_ready
        self.command = None

    def settimeout(self, t):
        pass

    def exec_command(self, cmd):
        self.command = cmd

    def shutdown_write(self):
        pass

    def recv_ready(self):
        return bool(self.chunks)

    def recv(self, n):
        return self.chunks.pop(0)

    def recv_stderr_ready(self):
        return False

    def exit_status_ready(self):
        return self.exit_ready and not self.chunks

    def recv_exit_status(self):
        return 0

    def close(self):
        pass


def _fakeSsh(monkeypatch, channel):
    class Transport:
        def open_session(self, timeout=10):
            return channel

    class Client:
        def get_transport(self):
            return Transport()
    monkeypatch.setattr(exec_job_runner.hosts, 'getConnection',
                        lambda entry: Client())




# ---------------------------------------------------------------- P0-3

def test_ssh_windows_shell_and_kill(env, monkeypatch):
    killed = []
    monkeypatch.setattr(exec_job_runner, 'killRemoteGroup',
                        lambda t, pid, windows=False:
                        killed.append((pid, windows)))
    for shell, entry in (('powershell', {'name': 'h1'}),
                         ('pwsh', {'name': 'h1'}),
                         ('', {'name': 'h1', 'os': 'windows'})):
        channel = _Channel(chunks=[b'__PID__777\r\n'], exit_ready=False)
        _fakeSsh(monkeypatch, channel)
        root, rec = _insertJob(env, 'job_000000000000a00c', shell=shell,
                               kind='ssh')
        cancel = threading.Event()
        cancel.set()
        exec_job_runner._ssh(root, rec, entry, 'Start-Sleep 9', cancel)
        assert ('pwsh.exe' if shell == 'pwsh' else 'powershell.exe') \
            in channel.command
        assert '-EncodedCommand' in channel.command
        assert rec['status'] == 'cancelled' and rec['pid'] == 777
    assert killed == [(777, True)] * 3


def test_ssh_pid_marker_anchored(env, monkeypatch):
    channel = _Channel(chunks=[b'evil__PID__999\nhello\n'])
    _fakeSsh(monkeypatch, channel)
    root, rec = _insertJob(env, 'job_000000000000a001', shell='bash',
                           kind='ssh')
    exec_job_runner._ssh(root, rec, {'name': 'h1'}, 'true',
                         threading.Event())
    assert rec['status'] == 'succeeded' and rec['pid'] is None
    with open(exec_job_store.paths(root, rec['jobId'])[1], 'rb') as f:
        assert f.read() == b'evil__PID__999\nhello\n'


def test_federation_shell_header_and_body_dict(env, monkeypatch):
    from flask import jsonify, request
    from modules import agent_api
    seen = {}

    def fakeExec():
        seen['json'] = request.get_json()
        seen['headers'] = dict(request.headers)
        return jsonify({'exit': 0, 'out': 'ok\n', 'err': ''})
    monkeypatch.setattr(agent_api, 'agentExec', fakeExec)
    root, rec = _insertJob(env, 'job_000000000000a002', node='XMU',
                           shell='powershell', kind='federation')
    exec_job_runner._federation(root, rec, 'Get-Date',
                                ('X-Deskport-Token', 'fedtok'),
                                env['app'], threading.Event())
    assert rec['status'] == 'succeeded'
    assert seen['json']['shell'] == 'powershell'
    assert seen['headers'].get('X-Deskport-Token') == 'fedtok'
    assert 'X-Agent-Token' not in seen['headers']
    # 非 dict body：error/transport_error，不崩
    monkeypatch.setattr(agent_api, 'agentExec',
                        lambda: (jsonify(['not-a-dict']), 200))
    root, rec = _insertJob(env, 'job_000000000000a003', node='XMU',
                           kind='federation')
    exec_job_runner._federation(root, rec, 'true', 'tok', env['app'],
                                threading.Event())
    assert rec['status'] == 'error'
    assert rec['error']['code'] == 'transport_error'


def test_federation_cancel_best_effort(env):
    _root, rec = _insertJob(env, 'job_000000000000a004', node='XMU',
                            kind='federation')
    resp = _post(env, '/api/agent/exec/jobs/%s/cancel' % rec['jobId'], {},
                 env['tokA'])
    body = resp.get_json()
    assert body['status'] == 'cancelled'
    assert body['cancelBestEffort'] is True


# ---------------------------------------------------------------- P1-5/6 CLI

def runCli(monkeypatch, tmp_path, argv, payload=None, boom=None,
           headers=None):
    cfg = {'default': 'hub', 'profiles': {
        'hub': {'url': 'http://hub:6789', 'token': 'tok', 'node': 'local'}}}
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(cli, 'CONFIG', str(path))

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    Resp.headers = headers or {}

    def fake(req, timeout=30):
        if boom:
            raise boom(req)
        return Resp(json.dumps(payload or {'ok': True}).encode()
                    if not isinstance(payload, bytes) else payload)
    monkeypatch.setattr(cli.urllib.request, 'urlopen', fake)
    # commands/envelope 共用同一 urllib 模块对象，patch 即全局生效
    code = 0
    try:
        cli.main(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    return code


def test_cli_peer_attach_legacy_server(monkeypatch, tmp_path, capsys):
    f = tmp_path / 'a.txt'
    f.write_text('hello')
    code = runCli(monkeypatch, tmp_path,
                  ['peer-message', 'Dot', 'hi', '--attach', str(f),
                   '--json'],
                  payload={'ok': True, 'seq': 7, 'attachments': [
                      {'name': 'a.txt', 'size': 5}]})   # 旧服务端无 sha256
    assert code == 1
    body = json.loads(capsys.readouterr().out)
    assert body['error']['code'] == 'attachment_unconfirmed_legacy'
    assert '勿盲目重发' in body['error']['message']
    assert body['data']['seq'] == 7


def test_cli_inbox_attachment_header_verify_and_http_error(
        monkeypatch, tmp_path, capsys):
    import urllib.error
    out = tmp_path / 'dl.bin'
    data = b'attachment-bytes'
    # 响应头 sha 不符：默认强校验，不落盘
    code = runCli(monkeypatch, tmp_path,
                  ['inbox-attachment', '3', '0', '--out', str(out),
                   '--json'],
                  payload=data,
                  headers={'X-Deskport-Attachment-Sha256': '0' * 64,
                           'X-Deskport-Attachment-Size': str(len(data))})
    assert code == 1 and not out.exists()
    body = json.loads(capsys.readouterr().out)
    assert body['error']['code'] == 'attachment_sha256_mismatch'
    # 响应头 size 不符
    code = runCli(monkeypatch, tmp_path,
                  ['inbox-attachment', '3', '0', '--out', str(out),
                   '--json'],
                  payload=data,
                  headers={'X-Deskport-Attachment-Sha256':
                           hashlib.sha256(data).hexdigest(),
                           'X-Deskport-Attachment-Size': '999'})
    assert code == 1 and not out.exists()
    body = json.loads(capsys.readouterr().out)
    assert body['error']['code'] == 'attachment_size_mismatch'
    # HTTP 错误保留 httpStatus 与服务端 code
    def boom(req):
        return urllib.error.HTTPError(
            req.full_url, 404, 'Not Found', {},
            io.BytesIO(b'{"error":"nope","code":"attachment_not_found"}'))
    code = runCli(monkeypatch, tmp_path,
                  ['inbox-attachment', '3', '0', '--out', str(out),
                   '--json'], boom=boom)
    assert code == 1
    body = json.loads(capsys.readouterr().out)
    assert body['error'] == {'code': 'attachment_not_found',
                             'message': '错误: 附件下载失败 HTTP 404 nope',
                             'httpStatus': 404}
    # --expect-sha256 格式非法
    code = runCli(monkeypatch, tmp_path,
                  ['inbox-attachment', '3', '0', '--out', str(out),
                   '--expect-sha256', ' xyz ', '--json'], payload=data)
    assert code == 1
    body = json.loads(capsys.readouterr().out)
    assert body['error']['code'] == 'invalid_argument'
    # outDir 不存在自动创建 + 头校验通过落盘
    nested = tmp_path / 'a' / 'b' / 'dl.bin'
    code = runCli(monkeypatch, tmp_path,
                  ['inbox-attachment', '3', '0', '--out', str(nested),
                   '--json'],
                  payload=data,
                  headers={'X-Deskport-Attachment-Sha256':
                           hashlib.sha256(data).hexdigest(),
                           'X-Deskport-Attachment-Size': str(len(data))})
    assert code == 0 and nested.read_bytes() == data
    capsys.readouterr()
