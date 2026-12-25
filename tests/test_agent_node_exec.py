# -*- coding: utf-8 -*-
"""agent node 单发 exec：认证、执行契约、超时进程组与输出上限。"""
import os
import subprocess
import sys

import pytest

import test_node_front_http as nodeHttpTests
from test_node_front_http import _req

_nodePath = nodeHttpTests._nodePath
frontHttp = nodeHttpTests.frontHttp


def test_front_http_exec_requires_token(frontHttp):
    status, body = _req(frontHttp.port, 'POST', '/api/exec',
                        {'command': 'hostname'}, token='')
    assert status == 401 and '认证失败' in body['error']


def test_front_http_exec_runs_command_and_cwd(frontHttp, tmp_path):
    import socket
    marker = tmp_path / 'cwd-marker'
    marker.write_text('here', encoding='utf-8')
    command = 'echo %s' % marker if os.name == 'nt' else 'cat ./cwd-marker'
    status, body = _req(frontHttp.port, 'POST', '/api/exec',
                        {'command': command, 'cwd': str(tmp_path),
                         'timeoutSec': 5})
    assert status == 200
    expected = str(marker) if os.name == 'nt' else 'here'
    assert body['exit'] == 0 and body['out'].strip() == expected
    assert body['timedOut'] is False and body['reason'] == ''
    assert isinstance(body['pid'], int) and body['timeoutSec'] == 5
    assert body['durationMs'] >= 0
    status, host = _req(frontHttp.port, 'POST', '/api/exec',
                        {'command': 'hostname', 'timeoutSec': 5})
    assert status == 200 and host['out'].strip() == socket.gethostname()


@pytest.mark.parametrize('data', [
    {}, {'command': ''}, {'command': 'x', 'timeoutSec': 0},
    {'command': 'x', 'timeoutSec': 601}, {'command': 'x', 'timeoutSec': True},
    {'command': 'x', 'timeoutSec': '5'}, {'command': 'x\x00y'},
    {'command': 'x', 'cwd': '/definitely/missing/deskport'},
])
def test_front_http_exec_validation(frontHttp, data):
    status, _ = _req(frontHttp.port, 'POST', '/api/exec', data)
    assert status == 400


def test_front_http_exec_timeout(frontHttp):
    command = subprocess.list2cmdline(
        [sys.executable, '-c', 'import time; time.sleep(30)'])
    status, body = _req(frontHttp.port, 'POST', '/api/exec',
                        {'command': command, 'timeoutSec': 1})
    assert status == 200 and body['timedOut'] is True, body['err']
    assert body['exit'] is None and body['reason'] == 'timeout'
    assert body['timeoutSec'] == 1 and body['durationMs'] < 10000


@pytest.mark.skipif(os.name == 'nt', reason='POSIX process group semantics')
def test_front_http_exec_timeout_kills_process_group(frontHttp, tmp_path):
    import shlex
    import time
    pidFile = tmp_path / 'child.pid'
    script = 'sleep 30 & echo $! > %s; wait' % shlex.quote(str(pidFile))
    status, body = _req(frontHttp.port, 'POST', '/api/exec',
                        {'command': script, 'timeoutSec': 1})
    assert status == 200 and body['timedOut'] is True
    pid = int(pidFile.read_text().strip())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_front_http_exec_caps_output(frontHttp):
    script = 'import sys; sys.stdout.write("a" * (2 * 1024 * 1024 + 100))'
    command = subprocess.list2cmdline([sys.executable, '-c', script])
    status, body = _req(frontHttp.port, 'POST', '/api/exec',
                        {'command': command, 'timeoutSec': 10})
    assert status == 200
    assert len(body['out'].encode()) == 2 * 1024 * 1024, body['err']
    assert body['outTruncated'] is True
