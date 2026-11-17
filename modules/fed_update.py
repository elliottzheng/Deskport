# -*- coding: utf-8 -*-
"""联邦更新分发 — 中枢把「当前这套代码」打成包推给成员，成员自己落盘并重启。

两条路都走同一套成员侧实现：

    中枢推送  设置页点「更新此机」→ POST /api/settings/federation/update-remote
              → 中枢把自己运行中的安装目录打成 zip（含 _manifest.json）→
              POST <成员>/api/federation/update（multipart + 成员令牌）
              → 成员交给 tools/fed_apply.py，脱离 web 进程做
                备份 → 覆盖 → 重启 → 健康检查，失败自动回滚。

    成员自拉  成员的 config.updateSource 写一个 zip 地址（GitHub zipball 也行），
              定时或手动 POST /api/federation/update {source} 自取、同样落盘重启。

安全与边界：
- 成员必须显式开 config.federationUpdate=true，缺省关（默认收包 = 默认被
  远程改代码，不能是缺省行为）；
- 只覆盖代码面（modules/frontend/agent_node/tools + 顶层 .py/.vbs），
  config.json、.venv、日志、状态目录永不进包、也不被覆盖；
- 不做依赖安装：pyproject 变了也不会 pip install，改了依赖要人上去；
- 重启先找 watchdog（30s 轮询会拉起），没有就调 start-hidden.vbs，
  两者都没有则只落盘、状态里写明「请手动重启」；
- 全程落 stateDir/fed-update/status.json，中枢可查。
"""
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import time
import zipfile
from urllib.parse import quote

import requests
from flask import Blueprint, jsonify, request

import config
import modules.meta as meta
from modules import events, federation

_log = logging.getLogger('fed-update')
blueprint = Blueprint('fed_update', __name__)

UPD_DIR = 'fed-update'
MB = 1024 * 1024
MAX_BUNDLE_MB = 64
PUSH_TIMEOUT = (5, 600)
# 打包含这些目录/文件：其余一律不进包（状态、配置、虚拟环境、日志、Git 元数据）
TOP_FILES = ('app.py', 'auth.py', 'config.py', 'config.example.json',
             'sessiond.py', 'watchdog.py', 'pyproject.toml', 'uv.lock',
             'README.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md',
             'start-hidden.vbs', 'start-watchdog.vbs', 'start-locald.vbs',
             'start-sshd.vbs', 'start-agentnode.vbs')
TOP_DIRS = ('modules', 'frontend', 'agent_node', 'tools', 'sdk')
SKIP_DIRS = {'__pycache__', '.venv', '.git', '.wt', '.run', '.tmp', 'logs',
             'node_modules', '.pytest_cache', '.pytest-tmp', '.deploy-backup',
             '.agents'}
SKIP_FILES = {'config.json', '.agent-token', '.deploy-version'}
SKIP_SUFFIX = ('.log', '.pyc', '.part')


def _enabled():
    """config.federationUpdate（缺省 False：默认收包 = 默认被远程改代码）。"""
    return config.load().get('federationUpdate') is True


def _source():
    return str(config.load().get('updateSource') or '').strip()


def _saveCfg(**changes):
    """config.py 有行数预算（存量只减不增），两个联邦更新键的读写放这里；
    走 config.load/_save 是同一份 mtime 缓存，改完即时生效。"""
    cfg = config.load()
    cfg.update(changes)
    config._save(cfg)      # noqa: PLC2701 同包复用配置写回


def _updDir():
    path = os.path.join(config.stateDir(), UPD_DIR)
    os.makedirs(path, exist_ok=True)
    return path


def _statusPath():
    return os.path.join(_updDir(), 'status.json')


def readStatus():
    try:
        with io.open(_statusPath(), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 * MB), b''):
            h.update(chunk)
    return h.hexdigest()


def _packFiles(base):
    """代码面清单 (相对路径, 正斜杠)。只走白名单，绝不"排除法扫全盘"。"""
    out = []
    for name in TOP_FILES:
        path = os.path.join(base, name)
        if os.path.isfile(path):
            out.append(name)
    for top in TOP_DIRS:
        root = os.path.join(base, top)
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for fn in sorted(filenames):
                if fn in SKIP_FILES or fn.endswith(SKIP_SUFFIX):
                    continue
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, base).replace(os.sep, '/')
                out.append(rel)
    return out


def buildBundle(force=False):
    """把当前安装目录打成 zip（带 _manifest.json）; 按构建号缓存在状态目录。"""
    base = meta.BASE_DIR
    build = meta.BUILD
    safe = ''.join(c for c in build if c.isalnum() or c in '-_.')[:60] or 'build'
    path = os.path.join(_updDir(), 'bundle-%s.zip' % safe)
    if os.path.isfile(path) and not force:
        return path, build, _sha256(path)

    files = _packFiles(base)
    manifest = {'build': build, 'generatedAt': time.strftime('%Y-%m-%d %H:%M:%S'),
                'files': {}}
    tmp = path + '.tmp'
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as z:
        for rel in files:
            full = os.path.join(base, rel)
            try:
                with open(full, 'rb') as f:
                    blob = f.read()
            except OSError:
                continue
            manifest['files'][rel] = hashlib.sha256(blob).hexdigest()
            z.writestr(rel, blob)
        z.writestr('_manifest.json',
                   json.dumps(manifest, ensure_ascii=False, indent=1))
    os.replace(tmp, path)
    return path, build, _sha256(path)


def _bundleBytes():
    path, build, sha = buildBundle()
    return path, build, sha


def _memberInfo(remote):
    """问成员：开没开联邦更新、现在是什么构建号。失败给 (None, 原因)。"""
    try:
        r = requests.get(remote['base'] + '/api/federation/update/info',
                         headers={'X-Deskport-Token': remote['token'],
                                  'X-Deskport-From': quote(config.getBrandName(), safe='')},
                         timeout=4)
        if r.status_code != 200:
            return None, '成员拒绝（HTTP %d）' % r.status_code
        return r.json(), ''
    except (requests.RequestException, ValueError) as exc:
        return None, '成员不可达: %s' % exc


def _memberStatus(remote):
    try:
        r = requests.get(remote['base'] + '/api/federation/update/status',
                         headers={'X-Deskport-Token': remote['token']}, timeout=4)
        return r.json() if r.status_code == 200 else {}, 'HTTP %d' % r.status_code
    except (requests.RequestException, ValueError) as exc:
        return {}, '成员不可达: %s' % exc


def _runHelper(zipPath, build):
    """以脱离进程启动落盘器：它要杀掉当前 web 进程，不能跑在请求里。"""
    helper = os.path.join(meta.BASE_DIR, 'tools', 'fed_apply.py')
    if not os.path.isfile(helper):
        return None, '缺少 tools/fed_apply.py（成员装的是老版本，先手动更新一次）'
    logPath = os.path.join(_updDir(), 'apply.log')
    cmd = [sys.executable, helper, '--zip', zipPath, '--build', build,
           '--root', meta.BASE_DIR, '--state-dir', config.stateDir(),
           '--health-url', 'http://127.0.0.1:%d/api/auth/status' % config.getPort(),
           '--kill-pid', str(os.getpid())]
    flags = 0x00000008 | 0x00000200 if os.name == 'nt' else 0   # DETACHED | NEW_GROUP
    with open(logPath, 'ab') as fh:
        proc = subprocess.Popen(cmd, cwd=config.stateDir(), stdin=subprocess.DEVNULL,
                               stdout=fh, stderr=subprocess.STDOUT,
                               close_fds=True, creationflags=flags)
    return proc, ''


def _download(source, dest):
    """成员自拉：源可以是 GitHub zipball 直链，写盘并返回 sha256。"""
    limit = MAX_BUNDLE_MB * MB
    h = hashlib.sha256()
    size = 0
    with requests.get(source, stream=True, timeout=(10, 300), allow_redirects=True) as r:
        if r.status_code != 200:
            raise ValueError('下载失败 HTTP %d' % r.status_code)
        with open(dest, 'wb') as f:
            for chunk in r.iter_content(256 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > limit:
                    raise ValueError('包超过 %dMB' % MAX_BUNDLE_MB)
                h.update(chunk)
                f.write(chunk)
    return h.hexdigest()


@blueprint.route('/api/settings/federation/update-config', methods=['POST'])
def updateConfig():
    """本机作为成员: 开不开联邦更新、自拉源地址（空 = 只收中枢推送）。"""
    data = request.get_json(silent=True) or {}
    if 'enabled' in data:
        _saveCfg(federationUpdate=data.get('enabled') is True)
    if 'source' in data:
        src = str(data.get('source') or '').strip()
        if src and not (src.startswith('http://') or src.startswith('https://')):
            return jsonify({'error': '自拉源只能是 http(s) 地址'}), 400
        _saveCfg(updateSource=src)
    events.log('settings.federation.update', '', 'ok',
               'enabled=%s source=%s' % (_enabled(), _source() or '-'),
               request.remote_addr or '')
    return jsonify({'enabled': _enabled(), 'source': _source(),
                    'build': meta.BUILD})


# ---------------------------------------------------------------- 中枢面

@blueprint.route('/api/settings/federation/update-status', methods=['GET'])
def hubStatus():
    """中枢看板: 本机构建号 + 每台成员的构建号/开关/最近一次落盘状态。"""
    mid = (request.args.get('id') or '').strip()
    remotes = [federation.findRemote(mid)] if mid else federation.remotes()
    out = {'hubBuild': meta.BUILD, 'members': []}
    for remote in [r for r in remotes if r]:
        info, why = _memberInfo(remote)
        row = {'id': remote['id'], 'name': remote['name'],
               'build': (info or {}).get('build') or '',
               'enabled': bool((info or {}).get('enabled')),
               'error': why}
        if mid:
            row['status'], row['statusError'] = _memberStatus(remote)
        out['members'].append(row)
    return jsonify(out)


@blueprint.route('/api/settings/federation/update-remote', methods=['POST'])
def hubPush():
    """把本机当前版本推给一台成员。中枢不落盘，由成员自己应用并重启。"""
    data = request.get_json(silent=True) or {}
    mid = str(data.get('id') or '').strip()
    remote = federation.findRemote(mid) if mid else None
    if not remote:
        return jsonify({'error': '联邦成员不存在: %s' % (mid or '(空)')}), 404
    path, build, sha = _bundleBytes()
    sizeMB = os.path.getsize(path) / MB
    headers = {'X-Deskport-Token': remote['token'],
               'X-Deskport-From': quote(config.getBrandName(), safe='')}
    try:
        with open(path, 'rb') as fh:
            r = requests.post(remote['base'] + '/api/federation/update',
                              headers=headers,
                              data={'build': build, 'sha256': sha},
                              files={'file': ('bundle.zip', fh, 'application/zip')},
                              timeout=PUSH_TIMEOUT)
    except requests.RequestException as exc:
        events.log('settings.federation.update', remote['name'], 'fail',
                   '推送失败: %s' % exc, request.remote_addr or '')
        return jsonify({'error': '成员 %s 不可达: %s' % (remote['name'], exc)}), 502
    try:
        payload = r.json()
    except ValueError:
        payload = {'raw': r.get_data(as_text=True)[:500]}
    events.log('settings.federation.update', remote['name'],
               'ok' if r.status_code < 300 else str(r.status_code),
               'build=%s %.1fMB %s' % (build, sizeMB, payload.get('error') or ''),
               request.remote_addr or '')
    out = {'build': build, 'sha256': sha, 'size': os.path.getsize(path),
           'member': payload}
    return jsonify(out), (200 if r.status_code < 300 else r.status_code)


# ---------------------------------------------------------------- 成员面

@blueprint.route('/api/federation/update/info', methods=['GET'])
def memberInfo():
    return jsonify({'enabled': _enabled(),
                    'build': meta.BUILD,
                    'installDir': meta.BASE_DIR,
                    'canApply': os.path.isfile(os.path.join(meta.BASE_DIR, 'tools',
                                                           'fed_apply.py')),
                    'maxBundleMB': MAX_BUNDLE_MB})


@blueprint.route('/api/federation/update/status', methods=['GET'])
def memberStatus():
    state = readStatus()
    state['build'] = meta.BUILD
    state['enabled'] = _enabled()
    return jsonify(state)


@blueprint.route('/api/federation/update', methods=['POST'])
def memberReceive():
    """成员收包（中枢推送）或自拉（source=URL），交给脱离进程落盘并重启。"""
    if not _enabled():
        return jsonify({'error': '本机未开启联邦更新（config.json 的 '
                                 'federationUpdate=true）；这是别人的机器代码，'
                                 '默认关'}), 403
    state = readStatus()
    if state.get('state') == 'running':
        return jsonify({'error': '上一轮更新还在进行', 'status': state}), 409

    build = (request.form.get('build') or request.args.get('build') or '').strip()
    want = (request.form.get('sha256') or request.args.get('sha256') or '').strip().lower()
    source = (request.form.get('source') or request.args.get('source') or '').strip()
    zpath = os.path.join(_updDir(), 'incoming.zip')
    try:
        if source:
            got = _download(source, zpath)
        else:
            f = request.files.get('file')
            if f is None:
                return jsonify({'error': '缺 file（推送）或 source（自拉）'}), 400
            f.save(zpath)
            got = _sha256(zpath)
    except (OSError, ValueError) as exc:
        return jsonify({'error': '收包失败: %s' % exc}), 400

    if want and got != want:
        os.remove(zpath) if os.path.isfile(zpath) else None
        return jsonify({'error': '包校验不符: 期望 %s, 实收 %s' % (want, got)}), 400
    try:
        with zipfile.ZipFile(zpath) as z:
            manifest = json.loads(z.read('_manifest.json').decode('utf-8'))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        return jsonify({'error': '不是有效的 Deskport 更新包: %s' % exc}), 400
    if not build:
        build = str(manifest.get('build') or '')
    proc, why = _runHelper(zpath, build)
    if proc is None:
        return jsonify({'error': why}), 400
    events.log('files.federation.update', '联邦更新', 'ok',
               'build=%s pid=%d from=%s' % (build, proc.pid,
                                            request.headers.get('X-Deskport-From', '')),
               request.remote_addr or '')
    return jsonify({'accepted': True, 'build': build, 'helperPid': proc.pid}), 202


def register(app):
    app.register_blueprint(blueprint)
