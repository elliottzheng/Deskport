# -*- coding: utf-8 -*-
"""联邦更新分发 — 中枢把「当前这套代码」打成包推给成员，成员自己落盘并重启。

中枢面（本模块）：打包（白名单 + _manifest.json）、看板（update-status）、
推送（update-remote，表单里带更新摘要字段）。成员面（收包/缓应用/落盘器
拉起/状态文件）在 modules/update_notes.py（批次 UPDATE-NOTES 拆出）：
    中枢推送  设置页点「更新此机」→ POST /api/settings/federation/update-remote
              → 中枢把自己运行中的安装目录打成 zip（含 _manifest.json 与
                update-summary.json 更新摘要）→
              POST <成员>/api/federation/update（multipart + 成员令牌 +
              title/urgency/summaryText/restart）
              → 成员交给 tools/fed_apply.py，脱离 web 进程做
                备份 → 覆盖 → 重启 → 健康检查，失败自动回滚。
              成员忙时非 critical 更新只存包，等空闲自动应用（见 update_notes）。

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
- 全程落 stateDir/fed-update/status.json，中枢可查；
- update-summary.json 是更新的「说明书」（缺什么/多急/断什么），部署门禁
  强制携带——没有摘要不许部署。
"""
import hashlib
import json
import logging
import os
import re
import time
import zipfile
from urllib.parse import quote

import requests
from flask import Blueprint, jsonify, request

import config
import modules.meta as meta
from modules import events, federation, update_notes

_log = logging.getLogger('fed-update')
blueprint = Blueprint('fed_update', __name__)

MB = 1024 * 1024
PUSH_TIMEOUT = (5, 600)
# 打包含这些目录/文件：其余一律不进包（状态、配置、虚拟环境、日志、Git 元数据）
TOP_FILES = ('app.py', 'auth.py', 'config.py', 'config.example.json',
             'sessiond.py', 'watchdog.py', 'pyproject.toml', 'uv.lock',
             'update-summary.json',
             'README.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md',
             'start-hidden.vbs', 'start-watchdog.vbs', 'start-locald.vbs',
             'start-sshd.vbs', 'start-agentnode.vbs')
TOP_DIRS = ('modules', 'frontend', 'agent_node', 'tools', 'sdk')
SKIP_DIRS = {'__pycache__', '.venv', '.git', '.wt', '.run', '.tmp', 'logs',
             'node_modules', '.pytest_cache', '.pytest-tmp', '.deploy-backup',
             '.agents'}
SKIP_FILES = {'config.json', '.agent-token', '.deploy-version'}
SKIP_SUFFIX = ('.log', '.pyc', '.part')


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
    """把当前安装目录打成 zip（带 _manifest.json）; 按构建号+代码版本缓存。"""
    base = meta.BASE_DIR
    build = meta.BUILD
    safe = ''.join(c for c in build if c.isalnum() or c in '-_.')[:60] or 'build'
    code = ''.join(c for c in meta.CODEREV if c.isalnum() or c in '-_.')[:16]
    if code:
        safe += '-' + code
    path = os.path.join(update_notes.updDir(), 'bundle-%s.zip' % safe)
    if os.path.isfile(path) and not force:
        return path, build, update_notes.sha256File(path)

    files = _packFiles(base)
    manifest = {'build': build, 'commit': meta.COMMIT, 'codeRev': meta.CODEREV,
                'dirty': meta.DIRTY,
                'generatedAt': time.strftime('%Y-%m-%d %H:%M:%S'), 'files': {}}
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
    return path, build, update_notes.sha256File(path)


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


# ---------------------------------------------------------------- 中枢面

@blueprint.route('/api/settings/federation/update-config', methods=['POST'])
def updateConfig():
    """本机作为成员: 开不开联邦更新、自拉源地址（空 = 只收中枢推送）。"""
    data = request.get_json(silent=True) or {}
    if 'enabled' in data:
        update_notes.saveCfg(federationUpdate=data.get('enabled') is True)
    if 'source' in data:
        src = str(data.get('source') or '').strip()
        if src and not (src.startswith('http://') or src.startswith('https://')):
            return jsonify({'error': '自拉源只能是 http(s) 地址'}), 400
        update_notes.saveCfg(updateSource=src)
    events.log('settings.federation.update', '', 'ok',
               'enabled=%s source=%s' % (update_notes.enabled(),
                                         update_notes.source() or '-'),
               request.remote_addr or '')
    return jsonify({'enabled': update_notes.enabled(),
                    'source': update_notes.source(), **meta.versionFields()})


@blueprint.route('/api/settings/federation/update-status', methods=['GET'])
def hubStatus():
    """中枢看板: 本机代码版本 + 每台成员的代码版本/构建号/落盘状态。

    hubUpdate = 本机当前版本的更新摘要（成员缺什么）；row.applied =
    成员当前版本自己声明的摘要（它有什么）——两相对照就是差距。"""
    mid = (request.args.get('id') or '').strip()
    remotes = [federation.findRemote(mid)] if mid else federation.remotes()
    hub = meta.versionFields()
    out = {'hubBuild': hub['build'], 'hubCommit': hub['commit'],
           'hubCodeRev': hub['codeRev'], 'hubDirty': hub['dirty'],
           'hubUpdate': update_notes.currentSummary(), 'members': []}
    for remote in [r for r in remotes if r]:
        info, why = _memberInfo(remote)
        member = info or {}
        comparison = ({'relation': 'unreachable', 'label': why} if why
                      else compareVersions(hub, member))
        row = {'id': remote['id'], 'name': remote['name'],
               'build': member.get('build') or '',
               'commit': member.get('commit') or '',
               'codeRev': codeRevOf(member), 'dirty': member.get('dirty') is True,
               'enabled': bool(member.get('enabled')),
               'applied': member.get('applied') or {},
               'error': why, 'relation': comparison['relation'],
               'relationLabel': comparison['label']}
        if mid:
            row['status'], row['statusError'] = _memberStatus(remote)
        out['members'].append(row)
    return jsonify(out)


@blueprint.route('/api/settings/federation/update-remote', methods=['POST'])
def hubPush():
    """把本机当前版本推给一台成员。中枢不落盘，由成员自己应用并重启。

    表单里带更新摘要字段（title/urgency/summaryText/restart）——成员据此
    显示「这次更新是什么」并决定立即应用还是等空闲（批次 UPDATE-NOTES）。"""
    data = request.get_json(silent=True) or {}
    mid = str(data.get('id') or '').strip()
    remote = federation.findRemote(mid) if mid else None
    if not remote:
        return jsonify({'error': '联邦成员不存在: %s' % (mid or '(空)')}), 404
    path, build, sha = _bundleBytes()
    sizeMB = os.path.getsize(path) / MB
    upd = update_notes.currentSummary()
    headers = {'X-Deskport-Token': remote['token'],
               'X-Deskport-From': quote(config.getBrandName(), safe='')}
    try:
        with open(path, 'rb') as fh:
            r = requests.post(remote['base'] + '/api/federation/update',
                              headers=headers,
                              data={'build': build, 'commit': meta.COMMIT,
                                    'codeRev': meta.CODEREV,
                                    'dirty': 'true' if meta.DIRTY else 'false',
                                    'sha256': sha,
                                    'title': str(upd.get('title') or '')[:200],
                                    'urgency': str(upd.get('urgency') or 'normal'),
                                    'summaryText': str(upd.get('summary') or '')[:600],
                                    'restart': str(upd.get('restart') or 'web-only')},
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
    out = {'build': build, 'commit': meta.COMMIT, 'codeRev': meta.CODEREV,
           'dirty': meta.DIRTY, 'sha256': sha, 'size': os.path.getsize(path),
           'member': payload, 'update': upd}
    return jsonify(out), (200 if r.status_code < 300 else r.status_code)


def register(app):
    app.register_blueprint(blueprint)
    update_notes.register(app)      # 成员面路由 + waiting-idle 接回
