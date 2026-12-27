# -*- coding: utf-8 -*-
"""版本、运行状态与诊断 — /api/version、/api/diagnostics。

build 是部署/静态资源缓存戳；commit 是 git HEAD，codeRev 在 dirty 时追加标记，
用于跨实例判断是否同一份代码。非 git 部署从 .deploy-version 读取代码版本。
"""
import datetime
import io
import json
import os
import platform
import re
import subprocess
import sys
import time
import zipfile

import psutil
from flask import jsonify, send_file

import config
import modules.internal_api as internal_api
from modules import task_events

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STARTED_AT = time.time()


def _dirtyValue(value):
    if value is True:
        return True
    if value is False or value is None:
        return False
    return str(value).strip().lower() in ('1', 'true', 'yes')


def _readDeploy(base):
    try:
        with open(os.path.join(base, '.deploy-version'), encoding='utf-8') as f:
            raw = f.read().strip()
    except OSError:
        return {'build': '', 'commit': '', 'dirty': False}
    if not raw:
        return {'build': '', 'commit': '', 'dirty': False}
    try:
        data = json.loads(raw)
    except ValueError:
        return {'build': raw, 'commit': '', 'dirty': False}
    if not isinstance(data, dict):
        return {'build': raw, 'commit': '', 'dirty': False}
    return {'build': str(data.get('build') or '').strip(),
            'commit': str(data.get('commit') or '').strip(),
            'dirty': _dirtyValue(data.get('dirty'))}


def _gitVersion(base):
    flags = 0x08000000 if os.name == 'nt' else 0
    try:
        out = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=base,
                             capture_output=True, text=True, timeout=3,
                             creationflags=flags)
        commit = (out.stdout or '').strip()
        if not commit:
            return '', False
        dirty = subprocess.run(['git', 'status', '--porcelain'], cwd=base,
                               capture_output=True, text=True, timeout=3,
                               creationflags=flags)
        return commit, bool((dirty.stdout or '').strip())
    except (OSError, subprocess.SubprocessError):
        return '', False


def _fallbackBuild(base):
    try:
        return str(int(os.path.getmtime(os.path.join(base, 'app.py'))))
    except OSError:
        return 'dev'


def versionInfo(baseDir=None):
    base = baseDir or BASE_DIR
    deploy = _readDeploy(base)
    if deploy['build']:
        # 联邦更新包落盘写 .deploy-version: git 仓成员代码被覆盖成 dirty,
        # build 若按 git 算成 <hash>-dirty-<ts> 永不等于目标 build, 对账卡 applying
        build, commit, dirty = deploy['build'], deploy['commit'], deploy['dirty']
    elif os.path.exists(os.path.join(base, '.git')):
        commit, dirty = _gitVersion(base)
        build = commit[:7] if commit else ''
        if dirty and build:
            build += '-dirty-' + str(int(STARTED_AT))
    else:
        build, commit, dirty = deploy['build'], deploy['commit'], deploy['dirty']
    if not build:
        build = _fallbackBuild(base)
    codeRev = commit + ('-dirty' if commit and dirty else '')
    return {'build': build, 'commit': commit, 'codeRev': codeRev, 'dirty': dirty}


_VERSION = versionInfo()
BUILD = _VERSION['build']
COMMIT = _VERSION['commit']
CODEREV = _VERSION['codeRev']
DIRTY = _VERSION['dirty']


def versionFields():
    return {'build': BUILD, 'commit': COMMIT, 'codeRev': CODEREV, 'dirty': DIRTY}


def codeRevOf(info):
    info = info or {}
    codeRev = str(info.get('codeRev') or '').strip()
    if codeRev:
        return codeRev
    commit = str(info.get('commit') or '').strip()
    return commit + ('-dirty' if commit and info.get('dirty') is True else '')


def _buildOrder(value):
    value = str(value or '').strip()
    return value if re.fullmatch(r'\d{8}-\d{6}', value) else ''


def compareVersions(hub, member):
    """代码版本优先；旧成员缺 commit 时回退构建戳。"""
    hubCode, memberCode = codeRevOf(hub), codeRevOf(member)
    hubBuild = str((hub or {}).get('build') or '').strip()
    memberBuild = str((member or {}).get('build') or '').strip()
    if hubCode and memberCode:
        if hubCode == memberCode:
            label = '同代码（构建戳不同）' if hubBuild != memberBuild else '同代码'
            return {'relation': 'same', 'label': label}
        order = (_buildOrder(hubBuild), _buildOrder(memberBuild))
        if all(order):
            if order[1] < order[0]:
                return {'relation': 'behind', 'label': '落后本机（代码版本不同）'}
            if order[1] > order[0]:
                return {'relation': 'ahead', 'label': '领先本机（代码版本不同）'}
        return {'relation': 'different', 'label': '代码版本不同（先后未知）'}
    if not hubBuild or not memberBuild:
        return {'relation': 'unknown', 'label': '版本信息不足，无法比较'}
    if hubBuild == memberBuild:
        return {'relation': 'same-build', 'label': '构建号一致（代码版本未知）'}
    order = (_buildOrder(hubBuild), _buildOrder(memberBuild))
    if all(order):
        if order[1] < order[0]:
            return {'relation': 'behind', 'label': '落后本机（按构建戳）'}
        if order[1] > order[0]:
            return {'relation': 'ahead', 'label': '领先本机（按构建戳）'}
    return {'relation': 'different', 'label': '构建号不同（代码版本未知）'}


def _daemons():
    return internal_api.services(timeout=1.5)


def _tail_errors(path, limit=5, maxBytes=256 * 1024):
    if not os.path.isfile(path):
        return []
    try:
        size = os.path.getsize(path)
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            if size > maxBytes:
                f.seek(size - maxBytes)
            lines = f.readlines()[-400:]
    except OSError:
        return []
    hits = [ln.rstrip() for ln in lines if ('Traceback' in ln or ' ERROR ' in ln
                                            or ln.startswith('ERROR'))]
    return hits[-limit:]


def _ports():
    out = []
    try:
        for conn in psutil.net_connections(kind='inet'):
            if conn.status == psutil.CONN_LISTEN and conn.laddr:
                out.append(conn.laddr.port)
    except (psutil.AccessDenied, OSError):
        return []
    return sorted(set(out))


def register(app):
    @app.route('/api/version')
    def version():
        return jsonify({
            **versionFields(),
            'startedAt': datetime.datetime.fromtimestamp(STARTED_AT)
                                    .strftime('%Y-%m-%d %H:%M:%S'),
            'uptimeSeconds': int(time.time() - STARTED_AT),
            'python': platform.python_version(),
            'proto': internal_api.PROTO,
            'daemons': _daemons(),
        })

    @app.route('/api/backup')
    def backup():
        """config.json + 状态目录 (跳过缩略图/锁文件/超大文件) 打包下载。"""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            cfg = os.path.join(BASE_DIR, 'config.json')
            if os.path.isfile(cfg):
                z.write(cfg, 'config.json')
            stateDir = config.stateDir()
            for dirpath, dirs, files in os.walk(stateDir):
                dirs[:] = [d for d in dirs if d not in ('thumbs', '__pycache__')]
                for name in files:
                    if name.endswith('.lock'):
                        continue
                    full = os.path.join(dirpath, name)
                    try:
                        if os.path.getsize(full) > 20 * 1024 * 1024:
                            continue
                    except OSError:
                        continue
                    rel = os.path.relpath(full, stateDir)
                    z.write(full, os.path.join('state', rel))
        buf.seek(0)
        stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M')
        return send_file(buf, mimetype='application/zip', as_attachment=True,
                         download_name='web-platform-backup-%s.zip' % stamp)

    @app.route('/api/diagnostics')
    def diagnostics():
        mem = psutil.virtual_memory()
        logs = {}
        for name in ('run.log', 'locald.log', 'sshd.log', 'watchdog.log'):
            path = os.path.join(BASE_DIR, name)
            if os.path.isfile(path):
                logs[name] = {'size': os.path.getsize(path),
                              'errors': _tail_errors(path)}
        sessions = {}
        for kind in ('local', 'ssh'):
            health = internal_api.health(kind, timeout=1.5)
            sessions[kind] = (health or {}).get('sessions')
        return jsonify({
            **versionFields(),
            'python': sys.version,
            'platform': platform.platform(),
            'pid': os.getpid(),
            'uptimeSeconds': int(time.time() - STARTED_AT),
            'memory': {'total': mem.total, 'available': mem.available,
                       'percent': mem.percent},
            'disks': [{'path': p.device, 'free': psutil.disk_usage(p.mountpoint).free}
                      for p in psutil.disk_partitions(all=False)
                      if p.fstype and 'cdrom' not in p.opts],
            'ports': _ports(),
            'daemons': _daemons(),
            'sessions': sessions,
            'logs': logs,
            'stateDir': config.stateDir(),
            # 批 PS1：jsonl 是事件唯一真相——写失败（重试后仍败）在此计数
            'taskLogWriteFailures': task_events.logWriteFailures(),
        })
