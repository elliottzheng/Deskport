# -*- coding: utf-8 -*-
"""联邦更新分发 — 中枢把「当前这套代码」打成包推给成员，成员自己落盘并重启。

中枢面（本模块）：打包（白名单 + _manifest.json）、看板（update-status）、
推送（update-remote，表单里带更新摘要字段）。成员面（收包/缓应用/落盘器
拉起/状态文件）在 modules/update_notes.py（批次 UPDATE-NOTES 拆出）：
    中枢推送  设置页点「更新此机」或「推送到全部可达成员」
              → POST /api/settings/federation/update-remote / update-all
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
import threading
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
_pushLock = threading.Lock()
_pushing = set()


def _summaryBlob(summary):
    return json.dumps(summary, ensure_ascii=False, indent=1).encode('utf-8')


def _cachedBundleMatches(path, build, summary):
    try:
        with zipfile.ZipFile(path) as z:
            manifest = json.loads(z.read('_manifest.json').decode('utf-8'))
            packed = json.loads(z.read('update-summary.json').decode('utf-8'))
        return manifest.get('build') == build and packed == summary
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return False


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
    summary = update_notes.currentSummary()
    summary['build'] = build
    summaryBlob = _summaryBlob(summary)
    safe = ''.join(c for c in build if c.isalnum() or c in '-_.')[:60] or 'build'
    path = os.path.join(update_notes.updDir(), 'bundle-%s.zip' % safe)
    if os.path.isfile(path) and not force and _cachedBundleMatches(path, build, summary):
        return path, build, update_notes.sha256File(path)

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
            if rel == 'update-summary.json':
                blob = summaryBlob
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
        data = r.json()
        if not isinstance(data, dict):
            return None, '成员响应格式错误'
        return data, ''
    except (requests.RequestException, ValueError) as exc:
        return None, '成员不可达: %s' % exc


def _memberStatus(remote):
    try:
        r = requests.get(remote['base'] + '/api/federation/update/status',
                         headers={'X-Deskport-Token': remote['token']}, timeout=4)
        return r.json() if r.status_code == 200 else {}, 'HTTP %d' % r.status_code
    except (requests.RequestException, ValueError) as exc:
        return {}, '成员不可达: %s' % exc


def _nodeView(item):
    status = item.get('modelStatus') or {}
    status = status if isinstance(status, dict) else {}
    good = sum(1 for v in status.values() if isinstance(v, dict) and v.get('usable') is True)
    bad = sum(1 for v in status.values() if isinstance(v, dict) and v.get('usable') is False)
    unknown = max(0, len(status) - good - bad)
    health = ('%d 可用 / %d 不可用 / %d 未确认' % (good, bad, unknown)
              if status else '未探测')
    return {'name': str(item.get('name') or ''), 'kind': str(item.get('kind') or ''),
            'via': str(item.get('via') or ''), 'os': str(item.get('os') or ''),
            'health': health, 'usable': good, 'unavailable': bad}


def _memberNodes(remote):
    try:
        r = requests.get(remote['base'] + '/api/tasks/nodes?modelStatus=1',
                         headers={'X-Deskport-Token': remote['token']}, timeout=4)
        if r.status_code != 200:
            return [], '成员执行点 HTTP %d' % r.status_code
        data = r.json()
        if not isinstance(data, dict) or not isinstance(data.get('nodes'), list):
            return [], '成员执行点响应格式错误'
        return [_nodeView(n) for n in data['nodes'] if isinstance(n, dict)], ''
    except (requests.RequestException, ValueError) as exc:
        return [], '成员执行点不可达: %s' % exc


def _memberDelta(info, hubUpdate):
    applied = info.get('applied') if isinstance(info.get('applied'), dict) else {}
    memberBuild = str(info.get('build') or '')
    appliedBuild = str(applied.get('summaryBuild') or applied.get('build') or '')
    buildMatch = bool(memberBuild and memberBuild == hubUpdate.get('build'))
    summaryMatch = (applied.get('title') == hubUpdate.get('title')
                    and applied.get('urgency') == hubUpdate.get('urgency'))
    return {'hubBuild': hubUpdate.get('build') or '', 'memberBuild': memberBuild,
            'buildMatch': buildMatch, 'hubTitle': hubUpdate.get('title') or '',
            'hubUrgency': hubUpdate.get('urgency') or '',
            'appliedBuild': appliedBuild, 'appliedTitle': applied.get('title') or '',
            'appliedUrgency': applied.get('urgency') or '',
            'summaryMatch': summaryMatch,
            'needsUpdate': bool(memberBuild) and (not buildMatch or not summaryMatch)}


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
                    'source': update_notes.source(),
                    'build': meta.BUILD})


@blueprint.route('/api/settings/federation/update-status', methods=['GET'])
def hubStatus():
    """中枢看板: 构建/摘要差异、成员开关与内部执行点（节点失败只降级本字段）。"""
    mid = (request.args.get('id') or '').strip()
    remotes = [federation.findRemote(mid)] if mid else federation.remotes()
    hubUpdate = update_notes.currentSummary()
    out = {'hubBuild': meta.BUILD, 'hubUpdate': hubUpdate,
           'hubUpdateStale': hubUpdate.get('summaryStale') is True,
           'hubUpdateReason': hubUpdate.get('summaryReason') or '', 'members': []}
    for remote in [r for r in remotes if r]:
        info, why = _memberInfo(remote)
        row = {'id': remote['id'], 'name': remote['name'],
               'build': (info or {}).get('build') or '',
               'enabled': bool((info or {}).get('enabled')),
               'applied': (info or {}).get('applied') or {},
               'error': why, 'delta': _memberDelta(info or {}, hubUpdate)}
        row['nodes'], row['nodesError'] = _memberNodes(remote) if not why else ([], why)
        if mid:
            row['status'], row['statusError'] = _memberStatus(remote)
        out['members'].append(row)
    return jsonify(out)


def _pushRemote(remote, path, build, sha, upd, fromAddr):
    if not _beginPush(remote['id']):
        return {'error': '成员 %s 已在推送中' % remote['name'], 'status': 'pushing'}, 409
    try:
        headers = {'X-Deskport-Token': remote['token'],
                   'X-Deskport-From': quote(config.getBrandName(), safe='')}
        try:
            with open(path, 'rb') as fh:
                r = requests.post(remote['base'] + '/api/federation/update',
                                  headers=headers,
                                  data={'build': build, 'sha256': sha,
                                        'title': str(upd.get('title') or '')[:200],
                                        'urgency': str(upd.get('urgency') or 'normal'),
                                        'summaryText': str(upd.get('summary') or '')[:600],
                                        'restart': str(upd.get('restart') or 'web-only')},
                                  files={'file': ('bundle.zip', fh, 'application/zip')},
                                  timeout=PUSH_TIMEOUT)
        except requests.RequestException as exc:
            events.log('settings.federation.update', remote['name'], 'fail',
                       '推送失败: %s' % exc, fromAddr)
            return {'error': '成员 %s 不可达: %s' % (remote['name'], exc)}, 502
        try:
            payload = r.json()
        except ValueError:
            payload = {'raw': r.get_data(as_text=True)[:500]}
        if not isinstance(payload, dict):
            payload = {'raw': str(payload)[:500]}
        stale = ' SUMMARY_STALE: %s' % upd.get('summaryReason') if upd.get('summaryStale') else ''
        events.log('settings.federation.update', remote['name'],
                   'ok' if r.status_code < 300 else str(r.status_code),
                   'build=%s %.1fMB%s %s' % (build, os.path.getsize(path) / MB,
                                            stale, payload.get('error') or ''), fromAddr)
        return {'build': build, 'sha256': sha, 'size': os.path.getsize(path),
                'member': payload, 'update': upd,
                'hubUpdateStale': upd.get('summaryStale') is True,
                'hubUpdateReason': upd.get('summaryReason') or ''}, r.status_code
    finally:
        _endPush(remote['id'])


def _beginPush(mid):
    with _pushLock:
        if mid in _pushing:
            return False
        _pushing.add(mid)
        return True


def _endPush(mid):
    with _pushLock:
        _pushing.discard(mid)


@blueprint.route('/api/settings/federation/update-remote', methods=['POST'])
def hubPush():
    """把本机当前版本推给一台成员；摘要过期仍推送并显式返回警告。"""
    data = request.get_json(silent=True) or {}
    mid = str(data.get('id') or '').strip()
    remote = federation.findRemote(mid) if mid else None
    if not remote:
        return jsonify({'error': '联邦成员不存在: %s' % (mid or '(空)')}), 404
    path, build, sha = _bundleBytes()
    payload, code = _pushRemote(remote, path, build, sha,
                                update_notes.currentSummary(), request.remote_addr or '')
    return jsonify(payload), (200 if 200 <= code < 300 else code)


@blueprint.route('/api/settings/federation/update-all', methods=['POST'])
def hubPushAll():
    """逐台推送全部可达且已开启的成员；单台失败不阻断后续成员。"""
    data = request.get_json(silent=True) or {}
    wanted = data.get('ids')
    if wanted is not None and (not isinstance(wanted, list)
                               or any(not isinstance(x, str) for x in wanted)):
        return jsonify({'error': 'ids 必须是字符串数组'}), 400
    selected = set(wanted or [])
    remotes = [r for r in federation.remotes() if not selected or r['id'] in selected]
    path, build, sha = _bundleBytes()
    upd = update_notes.currentSummary()
    out = {'build': build, 'results': [], 'skipped': [],
           'hubUpdateStale': upd.get('summaryStale') is True,
           'hubUpdateReason': upd.get('summaryReason') or ''}
    fromAddr = request.remote_addr or ''
    for remote in remotes:
        info, why = _memberInfo(remote)
        if why:
            out['skipped'].append({'id': remote['id'], 'name': remote['name'],
                                   'reason': why, 'code': 'unreachable'})
            continue
        if info.get('enabled') is not True:
            out['skipped'].append({'id': remote['id'], 'name': remote['name'],
                                   'reason': '成员未开启联邦更新', 'code': 'disabled'})
            continue
        payload, code = _pushRemote(remote, path, build, sha, upd, fromAddr)
        ok = 200 <= code < 300
        out['results'].append({'id': remote['id'], 'name': remote['name'], 'ok': ok,
                               'error': None if ok else (payload.get('error')
                                        or (payload.get('member') or {}).get('error')
                                        or 'HTTP %d' % code),
                               'member': payload.get('member'), 'update': upd})
    events.log('settings.federation.update-all', '', 'ok',
               'build=%s results=%d skipped=%d%s %s' % (
                   build, len(out['results']), len(out['skipped']),
                   ' SUMMARY_STALE' if out['hubUpdateStale'] else '',
                   ','.join('%s:%s' % (x['id'], x['code']) for x in out['skipped'])), fromAddr)
    return jsonify(out)


def register(app):
    app.register_blueprint(blueprint)
    update_notes.register(app)      # 成员面路由 + waiting-idle 接回
