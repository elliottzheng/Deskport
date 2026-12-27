# -*- coding: utf-8 -*-
"""Dot CLI 改进③回归：统一 versioned JSON envelope（全局/子命令 --json
一致）、exec --async 与 job-*/inbox-wait CLI、peer 附件 sha256 核查。
服务端 job/inbox 事件见 tests/test_dot_cli_improvements.py。"""
import hashlib
import importlib.util
import io
import json
import os

spec = importlib.util.spec_from_file_location(
    'deskport_cli_dot', os.path.join(os.path.dirname(__file__), '..', 'sdk',
                                     'deskport_cli.py'))
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)



def runCli(monkeypatch, tmp_path, argv, payload=None, boom=None):
    cfg = {'default': 'hub', 'profiles': {
        'hub': {'url': 'http://hub:6789', 'token': 'tok', 'node': 'local'}}}
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(cli, 'CONFIG', str(path))
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=30):
        calls.append((req.get_method(), req.full_url,
                      json.loads(req.data) if req.data else None))
        if boom:
            raise boom(req)
        return Resp(json.dumps(payload or {'ok': True}).encode())
    monkeypatch.setattr(cli.urllib.request, 'urlopen', fake)
    code = 0
    try:
        cli.main(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    return calls, code


def test_cli_json_envelope_global_and_per_command(monkeypatch, tmp_path,
                                                  capsys):
    for argv in (['--json', 'hosts'], ['hosts', '--json'],
                 ['--json', 'task-list'], ['task-list', '--json']):
        runCli(monkeypatch, tmp_path, argv, payload={'hosts': [], 'tasks': []})
        body = json.loads(capsys.readouterr().out)
        assert body['version'] == 1 and body['ok'] is True
        assert 'data' in body
    runCli(monkeypatch, tmp_path, ['hosts'], payload={'hosts': []})
    assert json.loads(capsys.readouterr().out) == {'hosts': []}  # 非 json 不变


def test_cli_json_error_envelope(monkeypatch, tmp_path, capsys):
    import urllib.error

    def boom(req):
        return urllib.error.HTTPError(
            req.full_url, 502, 'Bad Gateway', {},
            io.BytesIO(b'{"error":"member offline","code":"member_down"}'))
    _calls, code = runCli(monkeypatch, tmp_path, ['--json', 'hosts'],
                          boom=boom)
    assert code == 1
    body = json.loads(capsys.readouterr().out)
    assert body == {'version': 1, 'ok': False, 'error': {
        'code': 'member_down', 'message': '错误: HTTP 502 member offline',
        'httpStatus': 502}}
    _calls, code = runCli(monkeypatch, tmp_path, ['--json', 'badcmd'])
    assert code == 2
    assert json.loads(capsys.readouterr().out)['error']['code'] \
        == 'invalid_argument'


def test_cli_exec_async_and_job_commands(monkeypatch, tmp_path, capsys):
    calls, code = runCli(monkeypatch, tmp_path,
                         ['exec', '--async', '--json', '--idempotency-key',
                          'k9', '--', 'sleep', '9'],
                         payload={'jobId': 'job_abc', 'status': 'queued',
                                  'node': 'local'})
    assert code == 0 and calls[0][1].endswith('/api/agent/exec/jobs')
    assert calls[0][2]['idempotencyKey'] == 'k9'
    assert json.loads(capsys.readouterr().out)['data']['jobId'] == 'job_abc'
    calls, _ = runCli(monkeypatch, tmp_path, ['exec', '--async', '--', 'true'],
                      payload={'jobId': 'job_abc', 'status': 'queued',
                               'node': 'local'})
    assert 'job_id=job_abc' in capsys.readouterr().out
    calls, code = runCli(monkeypatch, tmp_path,
                         ['job-status', 'job_abc', '--wait', '5',
                          '--exit-code'],
                         payload={'status': 'failed', 'exitCode': 7})
    assert code == 7 and 'wait=5' in calls[0][1]
    capsys.readouterr()
    calls, code = runCli(monkeypatch, tmp_path, ['job-cancel', 'job_abc'],
                         payload={'status': 'cancelled'})
    assert calls[0][0] == 'POST' and calls[0][1].endswith('/cancel')
    capsys.readouterr()
    calls, _ = runCli(monkeypatch, tmp_path,
                      ['inbox-wait', '--since', '3', '--timeout', '9'],
                      payload={'events': [], 'cursor': 3, 'timedOut': True})
    assert '/api/agent/leads/inbox/wait?since=3&timeout=9' in calls[0][1]
    capsys.readouterr()


def test_cli_exec_sync_json_exit_code(monkeypatch, tmp_path, capsys):
    _c, code = runCli(monkeypatch, tmp_path, ['exec', '--json', '--', 'false'],
                      payload={'out': 'o', 'err': 'e', 'exit': 3})
    assert code == 3                        # 进程退出码镜像命令
    body = json.loads(capsys.readouterr().out)
    assert body['ok'] is True and body['data']['exitCode'] == 3
    assert body['data']['stdout'] == 'o' and body['data']['stderr'] == 'e'
    _c, code = runCli(monkeypatch, tmp_path, ['--json', 'exec', '--', 'sleep'],
                      payload={'out': '', 'err': '', 'exit': None,
                               'timedOut': True})
    assert code == 124
    assert json.loads(capsys.readouterr().out)['data']['timedOut'] is True


def test_cli_peer_attach_sha_verify(monkeypatch, tmp_path, capsys):
    f = tmp_path / 'a.txt'
    f.write_text('hello')
    digest = hashlib.sha256(b'hello').hexdigest()
    _c, code = runCli(monkeypatch, tmp_path,
                      ['peer-message', 'Dot', 'hi', '--attach', str(f),
                       '--json'],
                      payload={'ok': True, 'seq': 7, 'attachments': [
                          {'name': 'a.txt', 'size': 5, 'sha256': '0' * 64}]})
    assert code == 1
    body = json.loads(capsys.readouterr().out)
    assert body['ok'] is False
    assert body['error']['code'] == 'attachment_unconfirmed'
    assert body['data']['seq'] == 7         # 部分成功带 data
    _c, code = runCli(monkeypatch, tmp_path,
                      ['peer-message', 'Dot', 'hi', '--attach', str(f)],
                      payload={'ok': True, 'seq': 8, 'attachments': [
                          {'name': 'a.txt', 'size': 5, 'sha256': digest}]})
    assert code == 0
    capsys.readouterr()


def test_cli_inbox_attachment_expect_sha(monkeypatch, tmp_path, capsys):
    out = tmp_path / 'dl.bin'
    digest = hashlib.sha256(b'{"not": "bytes"}').hexdigest()
    _c, code = runCli(monkeypatch, tmp_path,
                      ['inbox-attachment', '3', '0', '--out', str(out),
                       '--expect-sha256', '0' * 64, '--json'],
                      payload={'not': 'bytes'})
    assert code == 1 and not out.exists()   # 不符不落盘
    body = json.loads(capsys.readouterr().out)
    assert body['error']['code'] == 'attachment_sha256_mismatch'
    _c, code = runCli(monkeypatch, tmp_path,
                      ['inbox-attachment', '3', '0', '--out', str(out),
                       '--expect-sha256', digest],
                      payload={'not': 'bytes'})
    assert code == 0 and out.read_bytes() == b'{"not": "bytes"}'
    body = json.loads(capsys.readouterr().out)
    assert body['sha256'] == digest and body['size'] == 16


def test_cli_every_subcommand_has_json_flag():
    src = open(os.path.join(os.path.dirname(__file__), '..', 'sdk',
                            'deskport_cli.py'), encoding='utf-8').read()
    # 所有子命令经 _sub() 建 parser（唯一 sub.add_parser 在 _sub 内），
    # _sub 给每个子命令加 --json —— flags 一致的机检
    assert src.count('sub.add_parser(') == 1
    assert "p.add_argument('--json'" in src
