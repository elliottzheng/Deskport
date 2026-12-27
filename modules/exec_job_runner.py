# -*- coding: utf-8 -*-
"""exec job 执行层：本机/SSH/联邦三条 runner，取消与超时真击杀。

本机整树击杀（Windows taskkill /T、POSIX 进程组 TERM→KILL）、SSH 远端
进程组击杀（同同步 exec 超时路径，__PID__ 标记剥离不进日志）；联邦成员
经线程内同步 exec 转发，取消只标记并丢弃回程结果（best-effort，成员侧
跑到其自身超时为止）。状态机与字段语义见 modules/agent_exec_jobs.py。
"""
import os
import re
import signal
import subprocess
import threading
import time

from modules import agent_api, exec_job_store as store
from modules import ssh_hosts as hosts
from modules.agent_local import (CREATE_NO_WINDOW, buildLocalCmd,
                                 killTree, normalizeLocalPath)
from modules.agent_tunnel import killRemoteGroup, buildExecScript

def run(root, rec, kind, hostEntry, command, token, app):
    runtime = store.RUNTIME.get(rec['jobId']) or {'cancel': threading.Event()}
    cancel = runtime['cancel']
    with store.SEMAPHORE:
        with store.LOCK:
            if rec.get('status') in store.TERMINAL:      # 排队期被取消
                return
            rec.update(status='running', startedAt=time.time())
            store.persist(root, rec)
        try:
            if kind == 'local':
                _local(root, rec, command, cancel)
            elif kind == 'ssh':
                _ssh(root, rec, hostEntry, command, cancel)
            else:
                _federation(root, rec, command, token, app, cancel)
        except Exception as e:      # 兜底：job 必须落终态，不许永远 running
            store.finish(root, rec, 'error', error={
                'code': 'transport_error',
                'message': '执行失败: %s' % type(e).__name__})
        finally:
            store.RUNTIME.pop(rec['jobId'], None)


def _deadline(rec):
    return time.monotonic() + int(rec.get('timeoutSec') or store.DEFAULT_TIMEOUT_SEC)


def _local(root, rec, command, cancel):
    argv, err = buildLocalCmd(command, rec.get('shell') or 'bash')
    if err:
        return store.finish(root, rec, 'error',
                       error={'code': 'shell_unavailable', 'message': err})
    nativeCwd = normalizeLocalPath(rec.get('cwd') or '') or None
    if nativeCwd and not os.path.isdir(nativeCwd):
        return store.finish(root, rec, 'error', error={
            'code': 'cwd_not_found',
            'message': 'cd: %s: No such file or directory' % nativeCwd})
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=nativeCwd, creationflags=CREATE_NO_WINDOW,
                            start_new_session=(os.name != 'nt'))
    with store.LOCK:
        rec['pid'] = proc.pid
        store.persist(root, rec)

    def _pump(pipe, stream):
        try:
            while True:
                chunk = pipe.read1(65536)
                if not chunk:
                    break
                store.append(root, rec, stream, chunk)
        except (OSError, ValueError):
            pass
    pumps = [threading.Thread(target=_pump, daemon=True,
                              args=(proc.stdout, 'stdout')),
             threading.Thread(target=_pump, daemon=True,
                              args=(proc.stderr, 'stderr'))]
    for pump in pumps:
        pump.start()
    deadline, outcome = _deadline(rec), ''
    while proc.poll() is None:
        if cancel.is_set():
            outcome = 'cancelled'
            _killLocal(proc)
            break
        if time.monotonic() >= deadline:
            outcome = 'timed_out'
            _killLocal(proc)
            break
        time.sleep(0.05)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    for pump in pumps:
        pump.join(timeout=2)
    if outcome == 'cancelled':
        return store.finish(root, rec, 'cancelled')
    if outcome == 'timed_out':
        return store.finish(root, rec, 'timed_out')
    code = proc.returncode if proc.returncode is not None else 1
    store.finish(root, rec, 'succeeded' if code == 0 else 'failed', exitCode=code)


def _killLocal(proc):
    if os.name == 'nt':
        killTree(proc.pid)
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _ssh(root, rec, hostEntry, command, cancel):
    try:
        client = hosts.getConnection(hostEntry)
        transport = client.get_transport()
        channel = transport.open_session(timeout=10)
    except Exception as e:
        return store.finish(root, rec, 'error', error={
            'code': 'transport_error', 'message': 'SSH 执行失败: %s' % e})
    channel.settimeout(1.0)
    channel.exec_command(buildExecScript(command, rec.get('cwd') or ''))
    channel.shutdown_write()
    deadline, outcome, pid = _deadline(rec), '', None
    head = bytearray()          # 首包找 __PID__ 标记，剥掉不进日志
    headDone = False
    try:
        while True:
            got = False
            if channel.recv_ready():
                chunk = channel.recv(65536)
                got = True
                if not headDone:
                    head += chunk
                    match = re.search(rb'__PID__(\d+)\r?\n', bytes(head))
                    if match:
                        pid = int(match.group(1))
                        with store.LOCK:
                            rec['pid'] = pid
                            store.persist(root, rec)
                        chunk = bytes(head[match.end():])
                        head, headDone = bytearray(), True
                        store.append(root, rec, 'stdout', chunk)
                    elif len(head) > 4096:
                        store.append(root, rec, 'stdout', bytes(head))
                        head, headDone = bytearray(), True
                else:
                    store.append(root, rec, 'stdout', chunk)
            if channel.recv_stderr_ready():
                store.append(root, rec, 'stderr', channel.recv_stderr(65536))
                got = True
            if channel.exit_status_ready() and not channel.recv_ready() \
                    and not channel.recv_stderr_ready():
                break
            if cancel.is_set() or time.monotonic() >= deadline:
                outcome = 'cancelled' if cancel.is_set() else 'timed_out'
                killRemoteGroup(transport, pid)
                break
            if not got:
                time.sleep(0.05)
        if head and not headDone:
            store.append(root, rec, 'stdout', bytes(head))
        while channel.recv_ready():
            store.append(root, rec, 'stdout', channel.recv(65536))
        while channel.recv_stderr_ready():
            store.append(root, rec, 'stderr', channel.recv_stderr(65536))
    except Exception as e:
        return store.finish(root, rec, 'error', error={
            'code': 'transport_error', 'message': 'SSH 执行失败: %s' % e})
    finally:
        try:
            channel.close()
        except Exception:
            pass
    if outcome:
        return store.finish(root, rec, outcome)
    code = channel.recv_exit_status() if channel.exit_status_ready() else None
    if code is None:
        return store.finish(root, rec, 'error', error={
            'code': 'transport_error', 'message': 'SSH 通道未返回退出码'})
    store.finish(root, rec, 'succeeded' if code == 0 else 'failed', exitCode=code)


def _federation(root, rec, command, token, app, cancel):
    """联邦成员 job：线程内以原令牌走同步 exec 转发（结果回程才有日志）。

    令牌只活在线程闭包内存里，不落盘。取消只标记 job 并丢弃回程结果，
    成员侧命令跑到其自身超时（≤600 秒）为止——文档已明示 best-effort。
    """
    payload = {'node': rec.get('node'), 'command': command,
               'cwd': rec.get('cwd') or '',
               'timeoutSec': min(int(rec.get('timeoutSec')
                                     or store.DEFAULT_TIMEOUT_SEC), 600)}
    headers = {}
    if token:
        headers['Authorization' if token.startswith('Bearer ')
                else 'X-Agent-Token'] = token
    with app.test_request_context('/api/agent/ssh/exec', method='POST',
                                  json=payload, headers=headers):
        resp = agent_api.agentExec()
    if isinstance(resp, tuple):
        resp, status = resp[0], resp[1]
    else:
        status = resp.status_code
    body = resp.get_json(silent=True) or {}
    store.append(root, rec, 'stdout', str(body.get('out') or '').encode())
    store.append(root, rec, 'stderr', str(body.get('err') or '').encode())
    if body.get('outTruncated'):
        rec['stdoutTruncated'] = True
    if body.get('pid'):
        rec['pid'] = body.get('pid')
    if status >= 400:
        return store.finish(root, rec, 'error', httpStatus=status, error={
            'code': str(body.get('code') or 'http_%d' % status),
            'message': str(body.get('error') or 'HTTP %d' % status)})
    if body.get('timedOut') or body.get('reason') == 'timeout':
        return store.finish(root, rec, 'timed_out')
    code = body.get('exit')
    if code is None:
        return store.finish(root, rec, 'error', httpStatus=status, error={
            'code': 'transport_error', 'message': '成员未返回退出码'})
    store.finish(root, rec, 'succeeded' if code == 0 else 'failed', exitCode=code)
