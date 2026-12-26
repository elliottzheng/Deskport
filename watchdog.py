# -*- coding: utf-8 -*-
"""看门狗 — 定期检查 web 与两个会话守护进程, 连续失败则用对应 vbs 拉起。

独立进程, 与 web/sessiond 互不依赖。检查间隔 30 秒, 连续 2 次失败才重启,
避免启动瞬间误判。日志写 watchdog.log (启动时按 10MB 轮转一次)。
"""
import datetime
import hashlib
import os
try:
    import msvcrt
except ImportError:
    msvcrt = None
    import fcntl
import subprocess
import sys
import time

import requests

import config

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, 'watchdog.log')
INTERVAL = 30
FAIL_THRESHOLD = 2

_lockHandle = None
_mutexHandle = None

CHECKS = [
    ('web', 'http://127.0.0.1:%d/api/auth/status', 'start-hidden.vbs'),
    ('local', 'http://127.0.0.1:%d/health', 'start-locald.vbs'),
    ('ssh', 'http://127.0.0.1:%d/health', 'start-sshd.vbs'),
]


def _brokerPort(kind):
    try:
        import json
        with open(config.sessiondBrokerPortPath(kind), encoding='utf-8') as f:
            return int(json.load(f).get('port') or 0)
    except (OSError, ValueError, TypeError):
        return 0


def _checks():
    """端口从 config.json 读取，与 web/sessiond 保持单一来源。"""
    ports = {
        'web': config.getPort(),
        'local': config.getSessiondPort('local'),
        'ssh': config.getSessiondPort('ssh'),
    }
    checks = [(name, url % ports[name], vbs) for name, url, vbs in CHECKS]
    for kind, vbs in (('local', 'start-session-broker-local.vbs'),
                      ('ssh', 'start-session-broker-ssh.vbs')):
        checks.append(('%s-broker' % kind,
                       'http://127.0.0.1:%d/health' % (_brokerPort(kind) or 0),
                       vbs))
    nodePort = config.getLocalAgentNodePort()
    if nodePort:
        checks.append(('anode', 'http://127.0.0.1:%d/health' % nodePort,
                       'start-agentnode.vbs'))
    return checks


def _rotate():
    try:
        if os.path.isfile(LOG_PATH) and os.path.getsize(LOG_PATH) > 10 * 1024 * 1024:
            backup = LOG_PATH + '.1'
            if os.path.isfile(backup):
                os.remove(backup)
            os.replace(LOG_PATH, backup)
    except OSError:
        pass


def log(message):
    line = '%s %s' % (datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), message)
    print(line, flush=True)
    try:
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass


def healthy(url):
    try:
        resp = requests.get(url, timeout=3)
        return resp.status_code < 500
    except requests.RequestException:
        return False


def launch(vbs):
    path = os.path.join(BASE_DIR, vbs)
    if not os.path.isfile(path):
        log('[MISS] %s not found' % vbs)
        return
    try:
        subprocess.Popen(['wscript.exe', path], cwd=BASE_DIR,
                         creationflags=0x08000000)
        log('[START] %s' % vbs)
    except OSError as e:
        log('[FAIL] launch %s: %s' % (vbs, e))


def _singleInstance():
    """同一状态目录只允许一个 watchdog 实例 (文件锁)。句柄保存在模块全局, 进程存活期间不释放。"""
    global _mutexHandle, _lockHandle
    # Windows 用命名互斥体：文件锁在并发启动时曾被绕过（2026-11-18 XMU 实测
    # 同一秒长出两个 watchdog，各自把整套服务拉成两份）。互斥体随进程死亡
    # 自动释放，看门狗死了也会被计划任务重新拉起，语义正好。
    if os.name == 'nt':
        import ctypes
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        # 互斥体名字不能带 \ 与 :（嵌入状态目录路径会 PATH_NOT_FOUND，
        # 错误码 3 → 检测不到已存在 → 两实例并存，XMU 2026-11-18 实测）。
        # 用状态目录哈希做名字，同安装恒互斥，不同安装互不干扰。
        digest = hashlib.sha256(
            str(config.statePath('watchdog.lock')).encode('utf-8')).hexdigest()[:16]
        name = r'Global\DeskportWatchdog-' + digest
        _mutexHandle = k32.CreateMutexW(None, False, name)
        # GetLastError 必须走 ctypes 自带快照：windll.kernel32.GetLastError
        # 会被类型转换污染成 0，导致"检测不到已存在"（2026-11-18 实测）
        if ctypes.get_last_error() == 183:                 # ERROR_ALREADY_EXISTS
            sys.exit(0)
        return
    fd = os.open(config.statePath('watchdog.lock'),
                 os.O_RDWR | os.O_CREAT, 0o666)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if msvcrt is not None:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        sys.exit(0)
    _lockHandle = fd


def main():
    _singleInstance()
    _rotate()
    log('[WATCHDOG] start pid=%d interval=%ds' % (os.getpid(), INTERVAL))
    failures = {name: 0 for name, _, _ in _checks()}
    while True:
        for name, url, vbs in _checks():
            if healthy(url):
                if failures[name]:
                    log('[OK] %s recovered' % name)
                failures[name] = 0
                continue
            failures[name] += 1
            log('[DOWN] %s (%d/%d)' % (name, failures[name], FAIL_THRESHOLD))
            if failures[name] >= FAIL_THRESHOLD:
                launch(vbs)
                failures[name] = 0
                time.sleep(8)     # 给被拉起进程一点启动时间
        time.sleep(INTERVAL)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)