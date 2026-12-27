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
    c = run(monkeypatch, tmp_path, ['peer-message', 'Dot-2', 'hi', '--ref', 'r1',
                                    '--context', '{"host":"xmu"}'])
    assert c[0][0] == 'POST' and c[0][1].endswith('/api/agent/message')
    assert c[0][3] == {'to': 'Dot-2', 'text': 'hi', 'ref': 'r1',
                       'context': {'host': 'xmu'}}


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


def test_call_verbs(monkeypatch, tmp_path):
    """call 动词原样下发: DELETE/PUT/PATCH 不能被 body 有无改写成 GET/POST。"""
    for method in ('PUT', 'PATCH', 'DELETE'):
        c = run(monkeypatch, tmp_path,
                ['call', method, '/api/x', '{"a":1}'])
        assert c[0][0] == method and c[0][3] == {'a': 1}
    # 无 body: DELETE 不带 body, PUT/PATCH 带 {} (服务端按 JSON 解析)
    assert run(monkeypatch, tmp_path, ['call', 'DELETE', '/api/x'])[0][3] is None
    assert run(monkeypatch, tmp_path, ['call', 'PUT', '/api/x'])[0][3] == {}
    assert run(monkeypatch, tmp_path, ['call', 'get', '/api/x'])[0][0] == 'GET'
    import pytest
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path, ['call', 'FETCH', '/api/x'])


def test_exec_timeout_exit_124(monkeypatch, tmp_path):
    """服务端超时 exit=None/timedOut 必须退 124, 不能当成功 0。"""
    import pytest
    with pytest.raises(SystemExit) as e:
        run(monkeypatch, tmp_path, ['exec', '--', 'sleep', '999'],
            payload={'out': '', 'err': '', 'exit': None, 'timedOut': True})
    assert e.value.code == 124
    # HTTP 层超时同样 124 (而非连接失败的文字退出)
    cfg = {'default': 'hub', 'profiles': {
        'hub': {'url': 'http://hub:6789', 'token': 'tok', 'node': 'local'}}}
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(cli, 'CONFIG', str(path))
    monkeypatch.setattr(cli.urllib.request, 'urlopen',
                        lambda req, timeout=30: (_ for _ in ()).throw(
                            TimeoutError('timed out')))
    with pytest.raises(SystemExit) as e:
        cli.main(['exec', '--', 'sleep', '999'])
    assert e.value.code == 124


def test_federation_remove_member_and_direct_ticket(monkeypatch, tmp_path):
    c = run(monkeypatch, tmp_path, ['federation', 'remove-member', 'xmu', 'i7'])
    assert c[0][1].endswith('/api/agent/federation/remove-member')
    assert c[0][3] == {'ids': ['xmu', 'i7']}
    c = run(monkeypatch, tmp_path, ['federation', 'remove-member', 'xmu,i7'])
    assert c[0][3] == {'ids': ['xmu', 'i7']}
    c = run(monkeypatch, tmp_path,
            ['federation', 'remove-member', '{"ids": ["xmu"]}'])
    assert c[0][3] == {'ids': ['xmu']}
    c = run(monkeypatch, tmp_path,
            ['federation', 'direct-ticket', 'xmu', '--tier', 'read'])
    assert c[0][1].endswith('/api/agent/federation/direct-ticket')
    assert c[0][3] == {'member': 'xmu', 'tier': 'read'}
    c = run(monkeypatch, tmp_path,
            ['federation', 'direct-ticket', '--member', 'i7'])
    assert c[0][3] == {'member': 'i7'}
    import pytest
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path, ['federation', 'remove-member'])
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path, ['federation', 'direct-ticket'])


def test_federation_invite_update_all_body_passthrough(monkeypatch, tmp_path):
    """Gemini 回归 3: invite/update-all 的 JSON body 不能被静默丢弃
    (invite revoke 曾变发新码, update-all ids 曾变全机群推送)。"""
    c = run(monkeypatch, tmp_path,
            ['federation', 'invite', '{"revoke": true}'])
    assert c[0][1].endswith('/api/agent/federation/invite')
    assert c[0][3] == {'revoke': True}
    c = run(monkeypatch, tmp_path,
            ['federation', 'update-all', '{"ids": ["m1"]}'])
    assert c[0][3] == {'ids': ['m1']}
    c = run(monkeypatch, tmp_path, ['federation', 'update-all'])
    assert c[0][3] == {}
    c = run(monkeypatch, tmp_path, ['federation', 'update-status'])
    assert c[0][0] == 'GET' and c[0][3] is None


def test_peer_attach_precheck_and_old_server(monkeypatch, tmp_path):
    """Neon P1-4：--attach 数量预检先于请求；旧服务端丢附件明确报错。"""
    import pytest
    f = tmp_path / 'a.txt'
    f.write_text('hello')
    with pytest.raises(SystemExit):      # 6 个附件：预检拦下，不发请求
        run(monkeypatch, tmp_path,
            ['peer-message', 'Dot-2', 'hi'] + ['--attach', str(f)] * 6)
    with pytest.raises(SystemExit):      # 旧服务端响应无 attachments
        run(monkeypatch, tmp_path,
            ['peer-message', 'Dot-2', 'hi', '--attach', str(f)],
            payload={'ok': True, 'seq': 7})
    import hashlib
    c = run(monkeypatch, tmp_path,
            ['peer-message', 'Dot-2', 'hi', '--attach', str(f)],
            payload={'ok': True, 'seq': 7, 'attachments': [
                {'name': 'a.txt', 'size': 5,
                 'sha256': hashlib.sha256(b'hello').hexdigest()}]})
    assert c[0][3]['attachments'][0]['name'] == 'a.txt'


def test_inbox_attachment_atomic_write(monkeypatch, tmp_path):
    """Neon P1-4：下载原子落盘，目录不留临时文件。"""
    out = tmp_path / 'dl.bin'
    out.write_bytes(b'old')
    run(monkeypatch, tmp_path, ['inbox-attachment', '3', '0',
                                '--out', str(out)],
        payload={'not': 'bytes'})        # run 的 fake 回 JSON 字节
    assert out.read_bytes() == b'{"not": "bytes"}'
    assert [p.name for p in tmp_path.iterdir()
            if p.name.startswith('.tmp-attach-')] == []
