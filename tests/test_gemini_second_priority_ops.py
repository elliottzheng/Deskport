# -*- coding: utf-8 -*-
"""Gemini 二次复审第二优先级 (运维面): Linux/macOS 自重启/反代真实 IP。"""
import os
import plistlib
import sys
from types import SimpleNamespace


from modules import client_ip


# ---------------------------------------------------------- 4) POSIX 自重启
def _load_restart():
    sys.path.insert(0, os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tools'))
    import fed_restart
    return fed_restart


def test_restart_systemd_user_and_launchd_and_nohup(tmp_path, monkeypatch):
    fed_restart = _load_restart()
    monkeypatch.setattr(os, 'name', 'posix')   # Windows 上也测 POSIX 分支
    monkeypatch.setattr(os, 'getuid', lambda: 501, raising=False)
    args = SimpleNamespace(kill_pid=4242, health_url='http://127.0.0.1:1/',
                           state_dir=str(tmp_path))
    run_calls = []
    monkeypatch.setattr(fed_restart, '_run',
                        lambda cmd: run_calls.append(cmd) or True)
    # systemd user unit: 让监督者重启, 不先杀进程
    monkeypatch.setattr(fed_restart, '_plan',
                        {'root': '/srv/app', 'unit': 'deskport.service',
                         'user': True, 'cmdline': ['python', 'app.py'],
                         'cwd': '/srv/app'})
    killed = []
    hooks = SimpleNamespace(killPid=lambda pid: killed.append(pid),
                            portGone=lambda url: True,
                            watchdogAlive=lambda root: False,
                            launch=lambda root: False, launchPosix=None)
    assert fed_restart.restart(args, '/srv/app', hooks) == \
        'systemd-user:deskport.service'
    assert run_calls[-1] == ['systemctl', '--user', 'restart',
                             'deskport.service']
    assert killed == []
    # launchd
    monkeypatch.setattr(fed_restart, '_plan',
                        {'root': '/srv/app', 'label': 'top.deskport',
                         'cmdline': ['python', 'app.py'], 'cwd': '/srv/app'})
    assert fed_restart.restart(args, '/srv/app', hooks) == \
        'launchd:top.deskport'
    assert run_calls[-1][:3] == ['launchctl', 'kickstart', '-k']
    # nohup 自拉起: 杀旧 pid 后拉起; 回滚轮杀自拉 pid 再拉
    launched = []

    def fake_posix(a, root, plan):
        launched.append(list(plan['cmdline']))
        plan['launchedPid'] = 9999
        return True

    hooks.launchPosix = fake_posix
    monkeypatch.setattr(fed_restart, '_plan',
                        {'root': '/srv/app',
                         'cmdline': ['/usr/bin/python3', '/srv/app/app.py'],
                         'cwd': '/srv/app'})
    assert fed_restart.restart(args, '/srv/app', hooks) == 'nohup'
    assert killed == [4242]
    assert fed_restart.restart(args, '/srv/app', hooks) == 'nohup'
    assert killed == [4242, 9999]       # 回滚杀自拉进程, 不抢端口
    assert launched == [['/usr/bin/python3', '/srv/app/app.py']] * 2


def test_restart_windows_path_unchanged(tmp_path, monkeypatch):
    fed_restart = _load_restart()
    args = SimpleNamespace(kill_pid=11, health_url='http://127.0.0.1:1/',
                           state_dir=str(tmp_path))
    monkeypatch.setattr(fed_restart, '_plan', {'root': '/srv/app'})
    monkeypatch.setattr(os, 'name', 'nt')
    hooks = SimpleNamespace(killPid=lambda pid: True,
                            portGone=lambda url: True,
                            watchdogAlive=lambda root: True,
                            launch=lambda root: True, launchPosix=None)
    assert fed_restart.restart(args, '/srv/app', hooks) == 'watchdog'
    hooks.watchdogAlive = lambda root: False
    assert fed_restart.restart(args, '/srv/app', hooks) == 'vbs'


def test_launchd_label_and_real_nohup_launch(tmp_path, monkeypatch):
    fed_restart = _load_restart()
    agents = tmp_path / 'Library' / 'LaunchAgents'
    agents.mkdir(parents=True)
    with open(agents / 'top.deskport.plist', 'wb') as fh:
        plistlib.dump({'Label': 'top.deskport',
                       'ProgramArguments': ['/usr/bin/python3',
                                            '/srv/app/app.py']}, fh)
    monkeypatch.setenv('HOME', str(tmp_path))
    # Windows expanduser 认 USERPROFILE 不认 HOME, 直接打桩
    monkeypatch.setattr(os.path, 'expanduser',
                        lambda p: p.replace('~', str(tmp_path), 1))
    assert fed_restart._launchdLabel('/srv/app') == 'top.deskport'
    assert fed_restart._launchdLabel('/srv/app/') == 'top.deskport'
    assert fed_restart._launchdLabel('/elsewhere') == ''
    if os.name == 'nt':
        return      # start_new_session/setsid 仅 POSIX, Windows 不真跑
    # 真自拉起一个短命进程
    args = SimpleNamespace(state_dir=str(tmp_path))
    plan = {'cmdline': [sys.executable, '-c', 'pass'], 'cwd': str(tmp_path)}
    assert fed_restart.launchPosix(args, str(tmp_path), plan)
    assert plan['launchedPid'] > 0


# ---------------------------------------------------------- 5) 反代真实 IP
def _req(remote, xff=None):
    headers = {'X-Forwarded-For': xff} if xff else {}
    return SimpleNamespace(remote_addr=remote, headers=headers)


def test_client_ip_default_distrusts_xff(monkeypatch):
    monkeypatch.setattr(client_ip.config, 'load', lambda: {})
    assert client_ip.clientIp(_req('203.0.113.9', '1.2.3.4')) == '203.0.113.9'
    monkeypatch.setattr(client_ip.config, 'load',
                        lambda: {'trustedProxies': []})
    assert client_ip.clientIp(_req('127.0.0.1', '1.2.3.4')) == '127.0.0.1'


def test_client_ip_trusted_proxy_chain(monkeypatch):
    monkeypatch.setattr(client_ip.config, 'load', lambda: {
        'trustedProxies': ['127.0.0.1', '10.0.0.0/8', '::1', '配错的']})
    # 隧道/反代在本机: 取 XFF 真实客户端
    assert client_ip.clientIp(_req('127.0.0.1', '203.0.113.9')) == \
        '203.0.113.9'
    # 链头伪造不生效: 从右跳过受信任跳, 第一个不受信任为准
    assert client_ip.clientIp(
        _req('127.0.0.1', '1.1.1.1, 203.0.113.9, 10.0.0.5')) == '203.0.113.9'
    # 来源不受信任: XFF 全忽略 (直连伪造绕不过限速)
    assert client_ip.clientIp(_req('198.51.100.7', '203.0.113.9')) == \
        '198.51.100.7'
    # 全链受信任取链头; 无 XFF 回来源; v6
    assert client_ip.clientIp(_req('127.0.0.1', '10.0.0.2, 10.0.0.3')) == \
        '10.0.0.2'
    assert client_ip.clientIp(_req('127.0.0.1')) == '127.0.0.1'
    assert client_ip.clientIp(_req('::1', '2001:db8::5')) == '2001:db8::5'
    assert client_ip.clientIp(_req('', '1.2.3.4')) == 'unknown'


def test_rate_limit_sites_share_client_ip():
    import auth
    from modules import cli_login
    from modules.federation import join as federation_join
    assert auth.clientIp is client_ip.clientIp
    assert cli_login.clientIp is client_ip.clientIp
    assert federation_join.clientIp is client_ip.clientIp
