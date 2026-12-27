# -*- coding: utf-8 -*-
"""联邦更新分发 — 中枢把「当前这套代码」打成包推给成员，成员自己落盘并重启。

中枢面（本模块）：打包（白名单 + _manifest.json）、看板（update-status）、
推送（update-remote/update-all）。成员面在 modules/update_notes.py。
构建号用于缓存与发布序号，commit/codeRev 用于跨实例判断同一份代码。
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
from modules import events, update_notes
from modules.federation import (core as federation, download as fed_download,
                                transport,
                                update_board as fed_update_board,
                                update_push as fed_update_push)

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
_downloadTokens = fed_download.TOKENS   # WS 拉包令牌 (宽限/次数见 fed_download)
_pushing = set()
codeRevOf = meta.codeRevOf
compareVersions = meta.compareVersions
# 成员状态/执行点查询在 fed_update_push (本文件撞 400 行预算), 别名保接缝
_memberStatus = fed_update_board.memberStatus
_nodeView = fed_update_board.nodeView
_memberNodes = fed_update_board.memberNodes
_memberDelta = fed_update_board.memberDelta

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
        ws = transport.is_ws(remote)   # WS 成员无 HTTP 上游可问
        info, why = fed_update_board.wsMemberInfo(remote) if ws \
            else _memberInfo(remote)
        member = info or {}
        comparison = ({'relation': 'unreachable', 'label': why} if why
                      else compareVersions(hub, member))
        row = {'id': remote['id'], 'name': remote['name'],
               'transport': remote.get('transport') or 'pull',
               'online': member.get('online') if ws else not why,
               'pushState': member.get('pushState') or '',
               'targetBuild': member.get('targetBuild') or meta.BUILD,
               'build': member.get('build') or '', 'commit': member.get('commit') or '',
               'codeRev': codeRevOf(member), 'dirty': member.get('dirty') is True,
               'enabled': bool(member.get('enabled')), 'applied': member.get('applied') or {},
               'error': why, 'relation': comparison['relation'],
               'relationLabel': comparison['label'],
               'delta': _memberDelta(member, hubUpdate, hub)}
        row['nodes'], row['nodesError'] = (
            ([_nodeView(n) for n in member.get('nodes') or []
              if isinstance(n, dict)], '') if ws
            else _memberNodes(remote) if not why else ([], why))
        if mid:
            row['status'], row['statusError'] = (
                (member.get('status') or {}, '') if ws
                else _memberStatus(remote))
            if not ws:   # pull 旧 done/failed 与落盘 pushState 对齐 (#2)
                fed_update_board.alignPullRow(row, remote)
        out['members'].append(row)
    return jsonify(out)

def _pushRemote(remote, path, build, sha, upd, fromAddr):
    if not _beginPush(remote['id']):
        return {'error': '成员 %s 已在推送中' % remote['name'], 'status': 'pushing', 'hubBusy': True}, 409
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
            payload = {'raw': (r.text or '')[:500]}   # requests 响应无 get_data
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
    """把本机当前版本推给一台成员: 后台任务执行 (打包+退避重试可达
    十余分钟, 不堵请求线程, Gemini 回归 4), 立即 202 受理; 进度/结果
    查 update-status 的落盘状态。摘要过期仍推送并显式返回警告。"""
    data = request.get_json(silent=True) or {}
    mid = str(data.get('id') or '').strip()
    remote = federation.findRemote(mid) if mid else None
    if not remote:
        return jsonify({'error': '联邦成员不存在: %s' % (mid or '(空)')}), 404
    upd = update_notes.currentSummary()
    fromAddr = request.remote_addr or ''

    def run():
        # pending 启动后才写 (#1): alreadyRunning 不覆写落盘状态
        fed_update_push.recordPending([remote], meta.BUILD, meta.CODEREV)
        path, build, sha = _bundleBytes()
        doPush = (lambda: _pushRemoteWs(remote, path, build, sha, upd)) \
            if transport.is_ws(remote) else \
            (lambda: _pushRemote(remote, path, build, sha, upd, fromAddr))
        return fed_update_push.pushWithRetry(remote, doPush, build,
                                            meta.CODEREV)
    started = fed_update_push.startJob('one:' + mid, run)
    return jsonify({'accepted': True, 'async': True,
                    'alreadyRunning': not started, 'id': mid,
                    'build': meta.BUILD, 'commit': meta.COMMIT,
                    'codeRev': meta.CODEREV, 'dirty': meta.DIRTY,
                    'pushState': 'pending', 'update': upd,
                    'hubUpdateStale': upd.get('summaryStale') is True,
                    'hubUpdateReason': upd.get('summaryReason') or ''}), 202
@blueprint.route('/api/settings/federation/update-all', methods=['POST'])
def hubPushAll():
    """推送全部/所选成员: 后台任务逐台 (有界并发见 pushAll) 执行,
    立即 202 受理不堵请求线程; 单台失败不阻断后续, 结果查
    update-status 落盘状态与 summary。"""
    data = request.get_json(silent=True) or {}
    wanted = data.get('ids')
    if wanted is not None and (not isinstance(wanted, list)
                               or any(not isinstance(x, str) for x in wanted)):
        return jsonify({'error': 'ids 必须是字符串数组'}), 400
    selected = set(wanted or [])
    remotes = [r for r in federation.remotes() if not selected or r['id'] in selected]
    upd = update_notes.currentSummary()
    fromAddr = request.remote_addr or ''

    def run():
        fed_update_push.recordPending(remotes, meta.BUILD, meta.CODEREV)
        path, build, sha = _bundleBytes()
        results, skipped, summary = fed_update_push.pushAll(
            remotes, build, meta.CODEREV,
            lambda r: _pushRemoteWs(r, path, build, sha, upd),
            lambda r: _pushRemote(r, path, build, sha, upd, fromAddr),
            _memberInfo)
        for row in results:
            row['update'] = upd
        events.log('settings.federation.update-all', '', 'ok',
                   'build=%s results=%d skipped=%d%s %s' % (
                       build, len(results), len(skipped),
                       ' SUMMARY_STALE' if upd.get('summaryStale') else '',
                       ','.join('%s:%s' % (x['id'], x['code'])
                                for x in skipped)), fromAddr)
        return results, skipped, summary
    # 任务键按 ids 子集哈希: 不同子集不互相吞 (同成员另有 _beginPush)
    subset = hashlib.sha256(','.join(sorted(
        r['id'] for r in remotes)).encode()).hexdigest()[:12]
    started = fed_update_push.startJob('all:' + subset, run)
    return jsonify({'accepted': True, 'async': True,
                    'alreadyRunning': not started,
                    'build': meta.BUILD, 'commit': meta.COMMIT,
                    'codeRev': meta.CODEREV, 'dirty': meta.DIRTY,
                    'members': [r['id'] for r in remotes],
                    'results': [], 'skipped': [],
                    'hubUpdateStale': upd.get('summaryStale') is True,
                    'hubUpdateReason': upd.get('summaryReason') or ''}), 202
@blueprint.route('/api/agent/federation/update-all', methods=['POST'])
def agentPushAll():
    """全权主管令牌推送成员更新 (主人指示: 推送不需主人手动点)。"""
    from modules.agent_api import requireAgentScope
    agent, err = requireAgentScope()
    if agent is None:
        return err
    return hubPushAll()
def _pushRemoteWs(remote, path, build, sha, upd):
    """WS 反向更新: 签名帧 update.offer 带一次性下载令牌, 成员出站拉包。
    与 pull 路径同口径: 同成员并发推送 409 拒绝 (手动推/补推/update-all
    不能叠), 错误结果归一成 HTTP 码 (超时/断连无 code 不能冒充 202)。"""
    from modules.federation.ws_hub import registry
    if not _beginPush(remote['id']):
        return {'error': '成员 %s 已在推送中' % remote['name'],
                'status': 'pushing', 'hubBusy': True}, 409
    token = fed_download.issue(remote['id'], path)
    try:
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
    finally:
        fed_download.revoke(token)   # 推送窗口结束即吊销, 宽限不外延
        _endPush(remote['id'])
    if not isinstance(result, dict) or result.get('error') == '成员离线':
        return {'code': 'offline', 'error': '成员离线'}, 502
    try:
        code = int(result.get('code') or 0)
    except (TypeError, ValueError):     # 如 error 帧 code='unsupported'
        code = 0
    if result.get('error') and not 400 <= code < 600:
        code = 502                      # 超时/断连/未知错误一律失败
    return result, code or 202

@blueprint.route('/api/federation/update/bundle', methods=['GET'])
def bundleDownload():
    """WS 成员拉包: 令牌 (签名帧内下发) 校验; 同成员宽限期内可短时
    重试 (次数封顶), 过期/超次/串成员 403 (fed_download.redeem)。"""
    from flask import send_file
    path = fed_download.redeem(
        request.headers.get('X-Deskport-Download-Token') or '',
        request.headers.get('X-Deskport-Member') or '')
    if not path or not os.path.isfile(path):
        return jsonify({'error': '下载令牌无效或已过期'}), 403
    return send_file(path, mimetype='application/zip',
                     download_name='bundle.zip')

def _repushOnOnline(conn, report):
    remote = federation.findRemote(conn.member_id)
    if not remote or not transport.is_ws(remote):
        return
    def repush(r):
        path, build, sha = _bundleBytes()
        fed_update_push.pushWithRetry(
            r, lambda: _pushRemoteWs(r, path, build, sha,
                                     update_notes.currentSummary()),
            build, meta.CODEREV)
    fed_update_push.onMemberOnline(remote, report, repush)

def register(app):
    app.register_blueprint(blueprint)
    app.register_blueprint(fed_update_push.blueprint)
    update_notes.register(app)
    from modules.federation.ws_hub import registry
    reg = registry()
    if _repushOnOnline not in reg.on_connect:   # 多次 create_app 防重复挂载
        reg.on_connect.append(_repushOnOnline)
