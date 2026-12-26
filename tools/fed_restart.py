# -*- coding: utf-8 -*-
"""联邦更新落盘后的进程重启 (fed_apply 拆出, 行数预算)。

方式按平台: Windows watchdog/start-hidden.vbs (原路径不回退);
Linux systemd unit (从旧进程 cgroup 识别, user/system 分档) 优先,
macOS launchd (LaunchAgents plist 指向本安装目录) 优先, 其余
POSIX 用 setsid/nohup 语义自拉起旧进程原命令。首次重启捕获的
计划 (unit/label/cmdline/自拉 pid) 留作回滚时复用: 回滚时旧 pid
已死, 靠计划再重启同一 unit/进程, 不会与新进程抢端口。
只用标准库 + psutil (可选); 不 import 本仓模块 (覆盖中)。
"""
import glob
import os
import plistlib
import re
import subprocess
import sys
import time

PORT_RELEASE_TIMEOUT = 40
_plan = {}      # 首次 restart 捕获: unit/user/label/cmdline/cwd/launchedPid


def killPid(pid):
    try:
        import psutil
        proc = psutil.Process(pid)
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except psutil.TimeoutExpired:
            proc.kill()
        return True
    except Exception:
        return False


def portGone(healthUrl):
    """健康端点连不上 = 旧进程确实走了。"""
    import urllib.error
    import urllib.request
    for _ in range(PORT_RELEASE_TIMEOUT * 2):
        try:
            with urllib.request.urlopen(healthUrl, timeout=1) as resp:
                resp.read(1)
        except urllib.error.HTTPError:
            return True          # 端口在、回错也算活着的是别人; 保守 True
        except Exception:
            return True
        time.sleep(0.5)
    return False


def watchdogAlive(root):
    """只看**这个安装目录**的 watchdog (多实例时别认错看门狗)。"""
    root = os.path.normcase(os.path.abspath(root))
    try:
        import psutil
        for proc in psutil.process_iter(['cmdline', 'cwd']):
            cmd = ' '.join(proc.info.get('cmdline') or [])
            if 'watchdog.py' not in cmd:
                continue
            cwd = proc.info.get('cwd') or ''
            if cwd and os.path.normcase(os.path.abspath(cwd)) == root:
                return True
    except Exception:
        pass
    return False


def launch(root):
    """Windows: start-hidden.vbs 脱离拉起 (原路径)。"""
    vbs = os.path.join(root, 'start-hidden.vbs')
    if not os.path.isfile(vbs):
        return False
    try:
        subprocess.Popen(['wscript.exe', vbs], cwd=root,
                         creationflags=0x00000008 | 0x00000200)
        return True
    except OSError:
        return False


def _snapshot(pid, root):
    """旧进程还活着时捕获 cmdline/cwd/systemd unit, 供自拉起与回滚。"""
    plan = {'cmdline': [sys.executable, os.path.join(root, 'app.py')],
            'cwd': root}
    if not pid:
        return plan
    try:
        import psutil
        proc = psutil.Process(pid)
        cmdline = [str(x) for x in (proc.cmdline() or []) if x]
        if cmdline:
            plan['cmdline'] = cmdline
        cwd = proc.cwd()
        if cwd and os.path.isdir(cwd):
            plan['cwd'] = cwd
    except Exception:
        pass
    try:    # Linux cgroup: .../user@1000.service/.../deskport.service
        with open('/proc/%d/cgroup' % pid, encoding='utf-8') as fh:
            cgroup = fh.read()
        units = re.findall(r'([\w@.\-]+\.service)', cgroup)
        units = [u for u in units if not u.startswith('user@')]
        if units:
            plan['unit'] = units[-1]
            plan['user'] = '/user.slice/' in cgroup or 'user@' in cgroup
    except OSError:
        pass
    return plan


def _launchdLabel(root):
    """macOS: ~/Library/LaunchAgents 里 ProgramArguments 指向本目录
    app.py 的 plist label; 找不到返回 ''。"""
    root = os.path.abspath(root)
    pattern = os.path.expanduser('~/Library/LaunchAgents/*.plist')
    for path in sorted(glob.glob(pattern)):
        try:
            with open(path, 'rb') as fh:
                data = plistlib.load(fh)
        except Exception:
            continue
        args = [str(x) for x in (data.get('ProgramArguments') or [])]
        workdir = str(data.get('WorkingDirectory') or '')
        if any(os.path.abspath(x) == os.path.join(root, 'app.py')
               for x in args) or os.path.abspath(workdir or '/') == root:
            if data.get('Label'):
                return str(data['Label'])
    return ''


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True,
                              timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def launchPosix(args, root, plan):
    """setsid/nohup 自拉起: 新会话脱离, 输出落 state-dir 日志。"""
    log_dir = os.path.join(args.state_dir, 'fed-update')
    try:
        os.makedirs(log_dir, exist_ok=True)
        fh = open(os.path.join(log_dir, 'restart.log'), 'ab')
    except OSError:
        fh = subprocess.DEVNULL
    try:
        proc = subprocess.Popen(plan['cmdline'], cwd=plan.get('cwd') or root,
                                stdin=subprocess.DEVNULL, stdout=fh,
                                stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True)
    except OSError:
        return False
    finally:
        if fh is not subprocess.DEVNULL:
            fh.close()
    plan['launchedPid'] = proc.pid
    return True


def restart(args, root, hooks=None):
    """重启 web 进程; 返回方式字符串, '' = 找不到重启方式。
    hooks: fed_apply 注入的 killPid/portGone/watchdogAlive/launch/
    launchPosix (测试接缝), 缺省用本模块实现。"""
    global _plan
    kill = getattr(hooks, 'killPid', None) or killPid
    gone = getattr(hooks, 'portGone', None) or portGone
    watch = getattr(hooks, 'watchdogAlive', None) or watchdogAlive
    win_launch = getattr(hooks, 'launch', None) or launch
    posix_launch = getattr(hooks, 'launchPosix', None) or launchPosix
    if not _plan or _plan.get('root') != root:
        _plan = dict(_snapshot(args.kill_pid, root), root=root)
        if sys.platform == 'darwin':
            _plan['label'] = _launchdLabel(root)
    plan = _plan
    if os.name == 'nt':
        if args.kill_pid:
            kill(args.kill_pid)
            gone(args.health_url)
        if watch(root):
            return 'watchdog'       # watchdog 30s 内拉起, 只等
        return 'vbs' if win_launch(root) else ''
    # POSIX: 监督者 (systemd/launchd) 在管就让它重启, 不先杀进程
    if plan.get('unit'):
        cmd = ['systemctl'] + (['--user'] if plan.get('user') else []) \
            + ['restart', plan['unit']]
        if _run(cmd):
            return 'systemd-user:%s' % plan['unit'] if plan.get('user') \
                else 'systemd:%s' % plan['unit']
    if plan.get('label'):
        target = 'gui/%d/%s' % (os.getuid(), plan['label'])
        if _run(['launchctl', 'kickstart', '-k', target]):
            return 'launchd:%s' % plan['label']
    # 自拉起: 先停当前进程 (首轮旧 pid / 回滚轮自拉 pid) 并等端口释放
    victim = plan.pop('launchedPid', 0) or args.kill_pid
    if victim:
        kill(victim)
        gone(args.health_url)
    return 'nohup' if posix_launch(args, root, plan) else ''
