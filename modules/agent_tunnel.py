# -*- coding: utf-8 -*-
"""agent node 的 SSH 传输层：direct-tcpip 隧道与非交互执行。

node 端口被防火墙过滤时，HTTP 请求经 SSH direct-tcpip 隧道转发：
本地 listener → paramiko channel → 远端 127.0.0.1:port。
连接断开由调用方捕获后 _dropTunnelsFor 强制重建；exec/script 共用同一
连接注册表，脚本正文只走 SFTP 临时文件，不拼进命令行。
"""
import atexit
import base64
import posixpath
import re
import secrets
import shlex
import socket
import threading
import time
from urllib.parse import urlparse

from modules import ssh_hosts as hosts
from modules.ssh_base import log

MAX_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_SCRIPT_BYTES = 256 * 1024
SCRIPT_INTERPRETERS = ('bash', 'python3', 'powershell')

_pool = {}
_poolLock = threading.Lock()


class _Tunnel:
    """本地 TCP listener → SSH direct-tcpip 通道的双向泵。"""

    def __init__(self, hostEntry, rhost, rport):
        self.transport = hosts.getConnection(hostEntry).get_transport()
        self.rhost, self.rport = rhost, rport
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        self.closed = False
        threading.Thread(target=self._acceptLoop, daemon=True).start()

    def healthy(self):
        return (not self.closed and self.transport is not None
                and self.transport.is_active())

    def _acceptLoop(self):
        while not self.closed:
            try:
                sock, addr = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._pump, args=(sock, addr),
                             daemon=True).start()

    def _pump(self, sock, addr):
        try:
            channel = self.transport.open_channel(
                'direct-tcpip', (self.rhost, self.rport), addr)
        except Exception:
            sock.close()
            return
        if channel is None:
            sock.close()
            return
        def downstream():
            try:
                while True:
                    data = channel.recv(32768)
                    if not data:
                        break
                    sock.sendall(data)
            except Exception:
                pass
            _shutdown(sock, channel)
        def upstream():
            try:
                while True:
                    data = sock.recv(32768)
                    if not data:
                        break
                    channel.sendall(data)
            except Exception:
                pass
            _shutdown(sock, channel)
        threading.Thread(target=downstream, daemon=True).start()
        upstream()

    def close(self):
        self.closed = True
        try:
            self.listener.close()
        except OSError:
            pass


def _shutdown(sock, channel):
    for closer in (sock.close, channel.close):
        try:
            closer()
        except Exception:
            pass


def _resolveViaHost(via):
    """SSH 主机解析：先 id 后 name（与 agent_api 同规则）。"""
    entry = hosts.findHost(via)
    if entry is not None:
        return entry
    wanted = str(via or '').strip().lower()
    for item in hosts.repo.all():
        if str(item.get('name') or '').strip().lower() == wanted:
            return item
    return None


def tunnelPort(node):
    """返回经 SSH 隧道后的本地端口；无 via 返回 None。失败抛异常。"""
    via = node.get('via') or ''
    if not via:
        return None
    entry = _resolveViaHost(via)
    if entry is None:
        raise RuntimeError('隧道主机不存在: %s' % via)
    parsed = urlparse(node['url'])
    rport = parsed.port or 8622
    rhost = '127.0.0.1'
    remote = node.get('remote') or ''
    if remote:
        parts = remote.rsplit(':', 1)
        rhost = parts[0] or rhost
        if len(parts) == 2 and parts[1].isdigit():
            rport = int(parts[1])
    key = (via, rhost, rport)
    with _poolLock:
        tunnel = _pool.get(key)
        if tunnel is not None and tunnel.healthy():
            return tunnel.port
        if tunnel is not None:
            tunnel.close()
        tunnel = _Tunnel(entry, rhost, rport)
        _pool[key] = tunnel
        return tunnel.port


def dropTunnelsFor(node):
    via = node.get('via') or ''
    with _poolLock:
        keys = [k for k in _pool if k[0] == via]
        tunnels = [_pool.pop(k) for k in keys]
    for tunnel in tunnels:
        tunnel.close()


def shutdownTunnels():
    with _poolLock:
        tunnels = list(_pool.values())
        _pool.clear()
    for tunnel in tunnels:
        tunnel.close()


# ---------------------------------------------------------------- 非交互执行

def buildExecScript(command, cwd):
    """固定 POSIX 外壳：命令只以 base64 进入内层 eval，并独立成进程组。"""
    b64 = base64.b64encode(command.encode('utf-8')).decode('ascii')
    inner = ('printf "__PID__%%s\\n" "$$"; '
             'eval "$(printf %%s %s | base64 -d)"' % b64)
    quoted = shlex.quote(inner)
    lines = ['export LANG=C.UTF-8 LC_ALL=C.UTF-8']
    if cwd:
        lines.append('cd -- ' + shlex.quote(cwd) + ' || exit')
    lines.append('if command -v setsid >/dev/null 2>&1; then')
    lines.append('  setsid -w bash -c ' + quoted)
    lines.append('else')
    lines.append('  bash -c ' + quoted)
    lines.append('fi')
    return '\n'.join(lines)


def _psQuote(value):
    return "'" + str(value).replace("'", "''") + "'"


def buildPowershellInvocation(path, args):
    argsText = ''.join(' ' + _psQuote(arg) for arg in args)
    return ('$global:LASTEXITCODE=0\n& %s%s\n$ok=$?\n$code=$LASTEXITCODE\n'
            'if ($code -ne 0) { exit $code }\nif (-not $ok) { exit 1 }\nexit 0'
            % (_psQuote(path), argsText))


def buildWindowsExecScript(command, cwd, exe='powershell.exe'):
    """Windows PowerShell 外壳；只编码调用行，不把脚本正文拼进命令行。"""
    lines = ['$ErrorActionPreference="Continue"',
             '[Console]::OutputEncoding=[Text.UTF8Encoding]::new()',
             'Write-Output "__PID__$PID"']
    if cwd:
        lines.append('Set-Location -LiteralPath ' + _psQuote(cwd))
    lines.append(command)
    encoded = base64.b64encode('\n'.join(lines).encode('utf-16-le')).decode('ascii')
    return (exe + ' -NoLogo -NoProfile -NonInteractive '
            '-ExecutionPolicy Bypass -EncodedCommand ' + encoded)


def _waitChannelExit(channel, timeout):
    deadline = time.monotonic() + timeout
    while not channel.exit_status_ready():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _runRemoteCommand(transport, command, timeout):
    channel = transport.open_session(timeout=5)
    try:
        channel.exec_command(command)
        if not _waitChannelExit(channel, timeout):
            return None
        return channel.recv_exit_status()
    finally:
        channel.close()


def _windowsWaitCommand(pid):
    script = ('$p=Get-Process -Id %d -ErrorAction SilentlyContinue; '
              'if ($p) { Wait-Process -Id %d -Timeout 5 -ErrorAction Stop }; '
              'exit 0' % (pid, pid))
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    return ('powershell.exe -NoProfile -NonInteractive '
            '-EncodedCommand ' + encoded)


def killRemoteGroup(transport, pid, windows=False):
    if not pid:
        return
    try:
        if windows:
            status = _runRemoteCommand(transport, 'taskkill /PID %d /T /F' % pid, 5)
            if status is None:
                log.warning('ssh taskkill timeout pid=%s', pid)
                return
            status = _runRemoteCommand(transport, _windowsWaitCommand(pid), 8)
            if status != 0:
                log.warning('ssh process still running after timeout pid=%s', pid)
            return
        ch = transport.open_session(timeout=5)
        ch.exec_command(
            'kill -TERM -- -%d 2>/dev/null; '
            'nohup sh -c \'sleep 1; kill -KILL -- -%d 2>/dev/null\' '
            '>/dev/null 2>&1 &' % (pid, pid))
        time.sleep(0.15)
        ch.close()
    except Exception as exc:
        log.warning('ssh kill failed pid=%s windows=%s error=%s', pid, windows, exc)


_killRemoteGroup = killRemoteGroup


def execOnHost(hostEntry, command, timeoutSec, cwd='', client=None, windows=False):
    """paramiko 非 pty 通道：轮询双流，超时整组击杀，返回原始字节结果。"""
    client = client or hosts.getConnection(hostEntry)
    transport = client.get_transport()
    channel = transport.open_session(timeout=10)
    channel.settimeout(1.0)
    channel.exec_command(buildWindowsExecScript(command, cwd) if windows
                         else buildExecScript(command, cwd))
    channel.shutdown_write()
    stdoutBuf = bytearray()
    stderrBuf = bytearray()
    deadline = time.monotonic() + timeoutSec
    timedOut = False
    while True:
        got = False
        if channel.recv_ready():
            stdoutBuf += channel.recv(65536)
            got = True
        if channel.recv_stderr_ready():
            stderrBuf += channel.recv_stderr(65536)
            got = True
        if channel.exit_status_ready() and not channel.recv_ready() \
                and not channel.recv_stderr_ready():
            break
        if time.monotonic() >= deadline:
            timedOut = True
            match = re.search(rb'__PID__(\d+)\r?\n', bytes(stdoutBuf))
            killRemoteGroup(transport, int(match.group(1)) if match else None,
                             windows=windows)
            break
        if not got:
            time.sleep(0.05)
    while channel.recv_ready():
        stdoutBuf += channel.recv(65536)
    while channel.recv_stderr_ready():
        stderrBuf += channel.recv_stderr(65536)
    match = re.search(rb'__PID__(\d+)\r?\n', bytes(stdoutBuf))
    pid = int(match.group(1)) if match else None
    if match:
        del stdoutBuf[match.start():match.end()]
    exitCode = channel.recv_exit_status() if channel.exit_status_ready() else None
    return {
        'exit': None if timedOut else exitCode,
        'out': bytes(stdoutBuf), 'err': bytes(stderrBuf),
        'timedOut': timedOut, 'reason': 'timeout' if timedOut else '',
        'pid': pid,
        'truncated': max(len(stdoutBuf), len(stderrBuf)) > MAX_OUTPUT_BYTES,
    }


def scriptBytes(script, interpreter):
    if interpreter == 'powershell':
        return b'\xef\xbb\xbf' + script
    return script


def _removeRemoteScript(sftp, path):
    for attempt in range(3):
        try:
            sftp.remove(path)
            return
        except Exception:
            time.sleep(0.1)
            if attempt == 2:
                log.warning('ssh script cleanup failed')


def execScriptOnHost(hostEntry, script, interpreter, args, timeoutSec, cwd=''):
    """SFTP 独占创建临时脚本，短命令执行， finally 清理；正文不进命令行。"""
    if interpreter not in SCRIPT_INTERPRETERS:
        raise ValueError('不支持的 interpreter: %s' % interpreter)
    if not script or len(script) > MAX_SCRIPT_BYTES or b'\x00' in script:
        raise ValueError('脚本为空、含 NUL 或超过大小上限')
    client = hosts.getConnection(hostEntry)
    sftp = client.open_sftp()
    path = None
    created = False
    try:
        suffix = {'bash': '.sh', 'python3': '.py', 'powershell': '.ps1'}[interpreter]
        path = posixpath.join(sftp.normalize('.'),
                              '.deskport-script-%s%s' % (secrets.token_hex(8), suffix))
        with sftp.open(path, 'wx') as handle:
            created = True
            payload = scriptBytes(script, interpreter)
            for offset in range(0, len(payload), 32768):
                handle.write(payload[offset:offset + 32768])
        try:
            sftp.chmod(path, 0o600)
        except OSError:
            pass
        if interpreter == 'powershell':
            command = buildPowershellInvocation(path, args)
        else:
            command = shlex.join([interpreter, path, *args])
        return execOnHost(hostEntry, command, timeoutSec, cwd, client=client,
                          windows=interpreter == 'powershell')
    finally:
        if created:
            _removeRemoteScript(sftp, path)
        try:
            sftp.close()
        except Exception:
            pass


atexit.register(shutdownTunnels)
