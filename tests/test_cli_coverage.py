# -*- coding: utf-8 -*-
"""CLI 全覆盖: mock urlopen 断言路径/方法/token 隔离。"""
import importlib.util
import io
import json
import os

spec = importlib.util.spec_from_file_location(
    'deskport_cli', os.path.join(os.path.dirname(__file__), '..', 'sdk',
                                 'deskport_cli.py'))
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def run(monkeypatch, tmp_path, argv, payload=None):
    cfg = {'default': 'hub', 'profiles': {
        'hub': {'url': 'http://hub:6789', 'token': 'tok-hub', 'node': 'local'},
        'xmu': {'url': 'http://xmu:6789', 'token': 'tok-xmu', 'node': 'local'}}}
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
                      req.headers.get('X-agent-token'),
                      json.loads(req.data) if req.data else None))
        return Resp(json.dumps(payload or {'ok': True}).encode())

    monkeypatch.setattr(cli.urllib.request, 'urlopen', fake)
    try:
        cli.main(argv)
    except SystemExit as e:
        if e.code not in (0, None):
            raise
    return calls


def test_simple_gets(monkeypatch, tmp_path):
    for cmd, path in [('hosts', '/api/agent/hosts'), ('lead', '/api/agent/lead'),
                      ('task-list', '/api/tasks'), ('wi-list', '/api/workitems'),
                      ('nodes', '/api/tasks/nodes')]:
        calls = run(monkeypatch, tmp_path, [cmd])
        assert calls[0][0] == 'GET' and calls[0][1].endswith(path)
        assert calls[0][2] == 'tok-hub'


def test_profile_isolation(monkeypatch, tmp_path):
    calls = run(monkeypatch, tmp_path, ['--profile', 'xmu', 'hosts'])
    assert calls[0][1].startswith('http://xmu:6789')
    assert calls[0][2] == 'tok-xmu'


def test_task_ops(monkeypatch, tmp_path):
    assert run(monkeypatch, tmp_path, ['task-status', 't1'])[0][1].endswith('/api/tasks/t1')
    c = run(monkeypatch, tmp_path, ['task-message', 't1', 'hi'])
    assert c[0][0] == 'POST' and c[0][3]['text'] == 'hi'
    c = run(monkeypatch, tmp_path, ['task-permission', 't1', 'r1', '--deny'])
    assert c[0][3] == {'requestId': 'r1', 'deny': True}
    c = run(monkeypatch, tmp_path, ['inbox-ack', '42'])
    assert c[0][3] == {'seq': 42}


def test_wi_feedback_federation_call(monkeypatch, tmp_path):
    c = run(monkeypatch, tmp_path, ['wi-new', '{"projectId":"p"}'])
    assert c[0][1].endswith('/api/workitems') and c[0][3]['projectId'] == 'p'
    c = run(monkeypatch, tmp_path, ['wi-decide', 'w1', 'integrate'])
    assert c[0][3]['action'] == 'integrate'
    c = run(monkeypatch, tmp_path, ['feedback', '--get', 'f1'])
    assert c[0][1].endswith('/api/agent/feedback/f1')
    c = run(monkeypatch, tmp_path, ['federation', 'update-all'])
    assert c[0][1].endswith('/api/agent/federation/update-all')
    c = run(monkeypatch, tmp_path, ['call', 'POST', '/api/x', '{"a":1}'])
    assert c[0][3] == {'a': 1}


def test_sftp_and_exec_exit(monkeypatch, tmp_path):
    f = tmp_path / 'a.txt'
    f.write_text('hello')
    c = run(monkeypatch, tmp_path, ['sftp-put', str(f), '/tmp/a.txt'])
    assert c[0][3]['sha256'] and c[0][3]['contentB64']
    import pytest
    with pytest.raises(SystemExit) as e:
        run(monkeypatch, tmp_path, ['exec', '--', 'false'],
            payload={'out': '', 'err': 'x', 'exit': 3})
    assert e.value.code == 3


def test_error_converged_no_traceback(monkeypatch, capsys):
    import io, urllib.error
    def boom(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 502, 'Bad Gateway', {},
                                     io.BytesIO(b'{"error":"member offline"}'))
    monkeypatch.setattr(cli.urllib.request, 'urlopen', boom)
    try:
        cli.call('http://x', '/api/tasks', 'tok')
        assert False
    except SystemExit as e:
        assert '502' in str(e) and 'member offline' in str(e)


def test_summary_and_json_flag(monkeypatch, capsys):
    cli._summary('nodes', {'nodes': [{'name': 'xmu', 'online': True,
                                      'os': 'windows', 'defaultCwd': 'C:/'}]})
    out = capsys.readouterr().out
    assert 'xmu' in out and '节点' in out
