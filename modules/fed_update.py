# -*- coding: utf-8 -*-
"""联邦更新分发 — 中枢把「当前这套代码」打成包推给成员，成员自己落盘并重启。

中枢面（本模块）：打包（白名单 + _manifest.json）、看板（update-status）、
推送（update-remote/update-all）。成员面在 modules/update_notes.py。
构建号用于缓存与发布序号，commit/codeRev 用于跨实例判断同一份代码。
"""
import hashlib
import json
import secrets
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
TOP_FILES = ('app.py', 'auth.py', 'config.py', 'config.example.json',
             'sessiond.py', 'session_broker.py', 'watchdog.py', 'pyproject.toml', 'uv.lock',
             'update-summary.json', 'README.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md',
             'start-hidden.vbs', 'start-watchdog.vbs', 'start-locald.vbs',
             'start-sshd.vbs', 'start-agentnode.vbs',
             'start-session-broker-local.vbs', 'start-session-broker-ssh.vbs')
TOP_DIRS = ('modules', 'frontend', 'agent_node', 'tools', 'sdk')
SKIP_DIRS = {'__pycache__', '.venv', '.git', '.wt', '.run', '.tmp', 'logs',
             'node_modules', '.pytest_cache', '.pytest-tmp', '.deploy-backup', '.agents'}
SKIP_FILES = {'config.json', '.agent-token', '.deploy-version'}
SKIP_SUFFIX = ('.log', '.pyc', '.part')
_pushLock = threading.Lock()
_downloadTokens = {}   # token -> (member_id, path, expire) WS 拉包一次性令牌
_pushing = set()
codeRevOf = meta.codeRevOf
compareVersions = meta.compareVersions

def _summaryBlob(summary):
    return json.dumps(summary, ensure_ascii=False, indent=1).encode('utf-8')

def _cachedBundleMatches(path, build, summary):
    try:
        with zipfile.ZipFile(path) as z:
            manifest = json.loads(z.read('_manifest.json').decode('utf-8'))
            packed = json.loads(z.read('update-summary.json').decode('utf-8'))
        return (manifest.get('build') == build and packed == summary
                and manifest.get('commit') == meta.COMMIT
                and manifest.get('codeRev') == meta.CODEREV
                and manifest.get('dirty') == meta.DIRTY)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return False

def _packFiles(base):
    """代码面清单 (相对路径, 正斜杠)。只走白名单，绝不排除法扫全盘。"""
    out = []
    for name in TOP_FILES:
        if os.path.isfile(os.path.join(base, name)):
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
                out.append(os.path.relpath(full, base).replace(os.sep, '/'))
    return out

def buildBundle(force=False):
    """把当前安装目录打成 zip；按构建号、代码版本与摘要缓存。"""
    base = meta.BASE_DIR
    build = meta.BUILD
    summary = update_notes.currentSummary()
    summary['build'] = build
    summaryBlob = _summaryBlob(summary)
    safe = ''.join(c for c in build if c.isalnum() or c in '-_.')[:60] or 'build'
    code = ''.join(c for c in meta.CODEREV if c.isalnum() or c in '-_.')[:16]
    if code:
        safe += '-' + code
    path = os.path.join(update_notes.updDir(), 'bundle-%s.zip' % safe)
    if os.path.isfile(path) and not force and _cachedBundleMatches(path, build, summary):
        return path, build, update_notes.sha256File(path)
    files = _packFiles(base)
    manifest = {'build': build, 'commit': meta.COMMIT, 'codeRev': meta.CODEREV,
                'dirty': meta.DIRTY, 'generatedAt': time.strftime('%Y-%m-%d %H:%M:%S'),
                'files': {}}
    tmp = path + '.tmp'
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as z:
        for rel in files:
            try:
                with open(os.path.join(base, rel), 'rb') as f:
                    blob = f.read()
            except OSError:
                continue
            if rel == 'update-summary.json':
                blob = summaryBlob
            manifest['files'][rel] = hashlib.sha256(blob).hexdigest()
            z.writestr(rel, blob)
        z.writestr('_manifest.json', json.dumps(manifest, ensure_ascii=False, indent=1))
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
        return (data, '') if isinstance(data, dict) else (None, '成员响应格式错误')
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

def _memberDelta(info, hubUpdate, hubVersion):
    applied = info.get('applied') if isinstance(info.get('applied'), dict) else {}
    hubBuild = str(hubUpdate.get('build') or hubVersion.get('build') or '')
    memberBuild = str(info.get('build') or '')
    appliedBuild = str(applied.get('summaryBuild') or applied.get('build') or '')
    buildMatch = bool(hubBuild and memberBuild and hubBuild == memberBuild)
    hubCode, memberCode = codeRevOf(hubVersion), codeRevOf(info)
    if hubCode and memberCode:
        compareBy = 'codeRev'
        codeRevMatch = hubCode == memberCode
        versionMatch = codeRevMatch
    else:
        compareBy = 'build' if hubBuild and memberBuild else ''
        codeRevMatch = None
        versionMatch = buildMatch if compareBy else False
    summaryMatch = (applied.get('title') == hubUpdate.get('title')
                    and applied.get('urgency') == hubUpdate.get('urgency'))
    return {'hubBuild': hubBuild, 'memberBuild': memberBuild,
            'buildMatch': buildMatch, 'hubCodeRev': hubCode, 'memberCodeRev': memberCode,
            'codeRevMatch': codeRevMatch, 'compareBy': compareBy,
            'versionMatch': versionMatch, 'hubTitle': hubUpdate.get('title') or '',
            'hubUrgency': hubUpdate.get('urgency') or '',
            'appliedBuild': appliedBuild, 'appliedTitle': applied.get('title') or '',
            'appliedUrgency': applied.get('urgency') or '', 'summaryMatch': summaryMatch,
            'needsUpdate': bool(compareBy) and (not versionMatch or not summaryMatch)}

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
               'enabled=%s source=%s' % (update_notes.enabled(), update_notes.source() or '-'),
               request.remote_addr or '')
    return jsonify({'enabled': update_notes.enabled(),
                    'source': update_notes.source(), **meta.versionFields()})

@blueprint.route('/api/settings/federation/update-status', methods=['GET'])
def hubStatus():
    """中枢看板: 代码版本、构建/摘要差异、成员开关与内部执行点。"""
    mid = (request.args.get('id') or '').strip()
    remotes = [federation.findRemote(mid)] if mid else federation.remotes()
    hub = meta.versionFields()
    hubUpdate = update_notes.currentSummary()
    out = {'hubBuild': hub['build'], 'hubCommit': hub['commit'],
           'hubCodeRev': hub['codeRev'], 'hubDirty': hub['dirty'], 'hubUpdate': hubUpdate,
           'hubUpdateStale': hubUpdate.get('summaryStale') is True,
           'hubUpdateReason': hubUpdate.get('summaryReason') or '', 'members': []}
    for remote in [r for r in remotes if r]:
        info, why = _memberInfo(remote)
        member = info or {}
        comparison = ({'relation': 'unreachable', 'label': why} if why
                      else compareVersions(hub, member))
        row = {'id': remote['id'], 'name': remote['name'],
               'build': member.get('build') or '', 'commit': member.get('commit') or '',
               'codeRev': codeRevOf(member), 'dirty': member.get('dirty') is True,
               'enabled': bool(member.get('enabled')), 'applied': member.get('applied') or {},
               'error': why, 'relation': comparison['relation'],
               'relationLabel': comparison['label'],
               'delta': _memberDelta(member, hubUpdate, hub)}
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
                                  data={'build': build, 'commit': meta.COMMIT,
                                        'codeRev': meta.CODEREV,
                                        'dirty': 'true' if meta.DIRTY else 'false',
                                        'sha256': sha, 'title': str(upd.get('title') or '')[:200],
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
        return {'build': build, 'commit': meta.COMMIT, 'codeRev': meta.CODEREV,
                'dirty': meta.DIRTY, 'sha256': sha, 'size': os.path.getsize(path),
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
    out = {'build': build, 'commit': meta.COMMIT, 'codeRev': meta.CODEREV,
           'dirty': meta.DIRTY, 'results': [], 'skipped': [],
           'hubUpdateStale': upd.get('summaryStale') is True,
           'hubUpdateReason': upd.get('summaryReason') or ''}
    fromAddr = request.remote_addr or ''
    for remote in remotes:
        if remote.get('transport') == 'ws':
            payload, code = _pushRemoteWs(remote, path, build, sha, upd)
            ok = code < 300 and payload.get('accepted') is True
            if payload.get('code') == 'offline':
                out['skipped'].append({'id': remote['id'], 'name': remote['name'],
                                       'reason': 'WS 成员离线', 'code': 'offline'})
            else:
                out['results'].append({'id': remote['id'], 'name': remote['name'],
                                       'ok': ok, 'via': 'ws',
                                       'error': None if ok else payload.get('error'),
                                       'member': payload, 'update': upd})
            continue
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
@blueprint.route('/api/agent/federation/update-all', methods=['POST'])
def agentPushAll():
    """全权主管令牌推送成员更新 (主人指示: 推送不需主人手动点)。"""
    from modules.agent_api import requireAgentScope
    agent, err = requireAgentScope()
    if agent is None:
        return err
    return hubPushAll()
def _pushRemoteWs(remote, path, build, sha, upd):
    """WS 反向更新: 签名帧 update.offer 带一次性下载令牌, 成员出站拉包。"""
    from modules.federation_ws import registry
    token = secrets.token_urlsafe(24)
    with _pushLock:
        _downloadTokens[token] = (remote['id'], path, time.time() + 600)
    result = registry().call(remote['id'], 'update.offer', {
        'build': build, 'commit': meta.COMMIT, 'codeRev': meta.CODEREV,
        'dirty': meta.DIRTY, 'sha256': sha, 'size': os.path.getsize(path),
        'title': str(upd.get('title') or '')[:200],
        'urgency': str(upd.get('urgency') or 'normal'),
        'summaryText': str(upd.get('summary') or '')[:600],
        'restart': str(upd.get('restart') or 'web-only'),
        'downloadPath': '/api/federation/update/bundle',
        'downloadToken': token}, actor='hub-owner',
        capability='update', need='read', timeout=330)
    with _pushLock:
        _downloadTokens.pop(token, None)
    if not isinstance(result, dict) or result.get('error') == '成员离线':
        return {'code': 'offline', 'error': '成员离线'}, 502
    return result, int(result.get('code') or 202)

@blueprint.route('/api/federation/update/bundle', methods=['GET'])
def bundleDownload():
    """WS 成员拉包: 一次性令牌 (签名帧内下发) 校验, 用后即焚。"""
    from flask import send_file
    token = request.headers.get('X-Deskport-Download-Token') or ''
    with _pushLock:
        entry = _downloadTokens.pop(token, None)
    if not entry or entry[2] < time.time() or not os.path.isfile(entry[1]):
        return jsonify({'error': '下载令牌无效或已过期'}), 403
    return send_file(entry[1], mimetype='application/zip',
                     download_name='bundle.zip')

def register(app):
    app.register_blueprint(blueprint)
    update_notes.register(app)
