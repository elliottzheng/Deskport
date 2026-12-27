# -*- coding: utf-8 -*-
"""CLI 登录链接 (Cloudflare 式): 智能体 `deskport login <url>` 发起,
主人已登录浏览器打开链接核对短码点确认, 或已接入的根全权 CLI 用
`deskport login-approve <code> <shortCode>` 审批; CLI 凭 pollSecret
轮询换 token+主管+profile。一次性码 5 分钟过期、用后即焚; 明文
token 只存内存不落盘; CLI 批出的 token canApproveCliLogin=False
阻断传递繁殖 (Neon 审 785bfca P0)。"""
import copy
import hashlib
import hmac
import html
import json
import os
import secrets
import tempfile
import threading
import time

from flask import Blueprint, jsonify, request, session

import config
from modules import events, leads_store
from modules.agent_api import agentFromRequest, agentHasScope, tokenHash, SCOPE_FULL
from modules.client_ip import clientIp

blueprint = Blueprint('cli_login', __name__)
_lock = threading.Lock()
TTL_SEC = 300
START_MAX_PER_IP = 5
START_WINDOW_SEC = 60.0
START_MAX_PENDING_PER_IP = 5
CONFIRM_MAX_PER_IP = 30
POLL_MAX_PER_IP = 120
APPROVE_MAX_PER_TOKEN = 10          # 每审批 token 每小时配额
APPROVE_WINDOW_SEC = 3600.0
KNOWN_SCOPES = ('full', 'upload', 'share', 'upload_remote')
_buckets = {}                       # (kind, key) -> [时间, ...]
_bucketLock = threading.Lock()
_issued = {}                        # codeHash -> (token, expiresAt) 仅内存

def _rateLimited(kind, key, limit, window):
    now = time.time()
    with _bucketLock:
        if len(_buckets) > 4096:
            for k in [k for k, v in _buckets.items()
                      if not v or now - v[-1] >= window]:
                del _buckets[k]
        recent = [t for t in _buckets.get((kind, key), [])
                  if now - t < window]
        if len(recent) >= limit:
            _buckets[(kind, key)] = recent
            return True
        recent.append(now)
        _buckets[(kind, key)] = recent
        return False

def _startRateLimited(ip):
    return _rateLimited('start', ip, START_MAX_PER_IP, START_WINDOW_SEC)

def _resetForTests():
    with _bucketLock:
        _buckets.clear()
    with _lock:
        _issued.clear()

def _path():
    return config.statePath('cli-login.json')

def _load():
    try:
        with open(_path(), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _save(data):
    parent = os.path.dirname(_path())
    os.makedirs(parent, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=parent, prefix='.cli-login-')
    try:
        if hasattr(os, 'fchmod'):   # Windows 无 fchmod (Gemini P0-2)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _path())
        try:
            os.chmod(_path(), 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def _hash(code):
    return hashlib.sha256(code.encode()).hexdigest()


def _prune(data):
    now = time.time()
    for k in [k for k, v in _issued.items() if v[1] <= now]:
        del _issued[k]
    return {k: v for k, v in data.items()
            if isinstance(v, dict) and v.get('expiresAt', 0) > now}


def _audit(name, result, detail, ip):
    events.log('cli.login', name, result, detail, ip)


def _approverInheritance(approver):
    """审批者权限继承校验: 返回 (row字段, error)。畸形一律拒绝
    (fail-closed), 不回退 default-full; 缺 scopes 的老根 token
    显式写 ['full']。"""
    if approver is None:            # 主人网页会话
        return {'scopes': [SCOPE_FULL], 'canApproveCliLogin': True}, None
    fields = {'canApproveCliLogin': False}
    if 'scopes' not in approver or approver.get('scopes') is None:
        fields['scopes'] = [SCOPE_FULL]
    else:
        scopes = approver['scopes']
        if (not isinstance(scopes, list) or not scopes or
                any(not isinstance(s, str) or s not in KNOWN_SCOPES
                    for s in scopes)):
            return None, '审批者 scopes 畸形, 拒绝签发'
        fields['scopes'] = list(scopes)
    if 'capabilities' in approver and approver['capabilities'] is not None:
        caps = approver['capabilities']
        if not isinstance(caps, list) or any(
                not isinstance(r, dict)
                or not isinstance(r.get('action'), str)
                or not r['action'].strip()
                or not isinstance(r.get('resource'), str)
                or not r['resource'].strip()
                or ('scope' in r and r['scope'] not in ('any', 'self'))
                for r in caps):
            return None, '审批者 capabilities 畸形, 拒绝签发'
        fields['capabilities'] = copy.deepcopy(caps)
    if 'onBehalfOf' in approver and approver['onBehalfOf'] is not None:
        if not isinstance(approver['onBehalfOf'], str):
            return None, '审批者 onBehalfOf 畸形, 拒绝签发'
        fields['onBehalfOf'] = approver['onBehalfOf']
    return fields, None


@blueprint.route('/api/agent/cli/login/start', methods=['POST'])
def login_start():
    data = request.get_json(force=True, silent=True) or {}
    name = str(data.get('name') or 'cli-agent').strip()[:40] or 'cli-agent'
    ip = clientIp(request)
    if _startRateLimited(ip):
        _audit(name, 'locked', 'start rate limited', ip)
        return jsonify({'error': '尝试次数过多, 请稍后再试'}), 429
    code = secrets.token_urlsafe(24)
    poll_secret = secrets.token_urlsafe(24)
    short = '%04d' % secrets.randbelow(10000)
    with _lock:
        store = _prune(_load())
        if len(store) >= 20 or sum(
                1 for v in store.values()
                if v.get('from') == ip) >= START_MAX_PENDING_PER_IP:
            return jsonify({'error': '待确认登录过多, 稍后再试'}), 429
        req = agentFromRequest() or {}
        store[_hash(code)] = {
            'name': name, 'shortCode': short, 'status': 'pending',
            'expiresAt': time.time() + TTL_SEC, 'from': ip,
            'pollSecretHash': _hash(poll_secret),
            'requesterTokenId': str(req.get('id') or ''),
            'requesterLead': str(req.get('lead') or '')}
        _save(store)
    _audit(name, 'ok', '登录链接已生成', ip)
    return jsonify({'code': code, 'pollSecret': poll_secret,
                    'shortCode': short,
                    'loginPath': '/cli/login?code=' + code,
                    'expiresInSec': TTL_SEC})


@blueprint.route('/cli/login')
def login_page():
    code = request.args.get('code') or ''
    with _lock:
        entry = _prune(_load()).get(_hash(code))
    if not entry:
        return '<h1>链接无效或已过期</h1>', 404
    if not session.get('authenticated'):
        return ('<h1>请先登录 Deskport</h1><p>登录后重新打开此链接。</p>'
                '<p><a href="/login">去登录</a></p>'), 401
    csrf = secrets.token_urlsafe(16)
    session['cliLoginCsrf'] = csrf
    return ('<h1>确认 CLI 登录</h1>'
            '<p>申请者: <b>%s</b></p><p>短码: <b>%s</b>（与 CLI 显示一致才确认）</p>'
            '<p>权限: 智能体主管（派任务/exec/文件, 按共享范围）</p>'
            '<form method="post" action="/api/agent/cli/login/confirm">'
            '<input type="hidden" name="code" value="%s">'
            '<input type="hidden" name="shortCode" value="%s">'
            '<input type="hidden" name="csrf" value="%s">'
            '<label><input type="checkbox" value="true" name="rebind">'
            ' 重绑同名已有主管（吊销其旧 token）</label><br>'
            '<button type="submit">确认登录</button></form>'
            % (html.escape(entry['name']), entry['shortCode'],
               html.escape(code, quote=True), entry['shortCode'], csrf))


def _parseBool(v):
    if v is True or v == 1 and not isinstance(v, bool):
        return True
    if isinstance(v, str) and v.strip().lower() in ('true', '1', 'on', 'yes'):
        return True
    if v is None or v is False or v == 0 or (
            isinstance(v, str) and v.strip().lower() in ('', 'false', '0', 'off', 'no')):
        return False
    return None


def _confirmError(msg, status, name, detail, ip):
    _audit(name, 'deny', detail, ip)
    return jsonify({'error': msg}), status


@blueprint.route('/api/agent/cli/login/confirm', methods=['POST'])
def login_confirm():
    ip = clientIp(request)
    body = request.get_json(silent=True) or {}
    code = str(request.form.get('code') or body.get('code') or '')
    short = str(request.form.get('shortCode') or body.get('shortCode') or '')
    if _rateLimited('confirm', ip, CONFIRM_MAX_PER_IP, START_WINDOW_SEC):
        return _confirmError('尝试次数过多, 请稍后再试', 429, '',
                             'confirm rate limited', ip)
    approver = None
    if not session.get('authenticated'):
        # 主体白名单: 仅普通 agentToken 的根全权 CLI 可审批;
        # federation/device/direct-ticket 与联邦头一律拒 (Neon P0-1)。
        if (request.headers.get('X-Deskport-Token') or
                request.headers.get('X-Deskport-Ticket')):
            return _confirmError('联邦/票据主体不能审批 CLI 登录', 403, '',
                                 'approver kind denied header', ip)
        approver = agentFromRequest()
        if approver is None:
            return _confirmError('请先登录或用全权 CLI token 审批', 401,
                                 '', 'approver missing', ip)
        if str(approver.get('kind') or '') not in ('', 'agent'):
            return _confirmError('该主体不能审批 CLI 登录', 403,
                                 approver.get('name') or '',
                                 'approver kind=%s denied' % approver.get('kind'), ip)
        if approver.get('canApproveCliLogin', True) is not True:
            return _confirmError('该 token 无 CLI 登录审批权', 403,
                                 approver.get('name') or '',
                                 'approver canApproveCliLogin denied id=%s'
                                 % approver.get('id'), ip)
        if not agentHasScope(approver, SCOPE_FULL):
            return _confirmError('令牌无此权限', 403,
                                 approver.get('name') or '',
                                 'approver not full id=%s' % approver.get('id'), ip)
    elif request.form:
        csrf = session.pop('cliLoginCsrf', '')
        if not csrf or not hmac.compare_digest(
                csrf, str(request.form.get('csrf') or '')):
            return _confirmError('表单已过期, 重新打开确认页', 403, '',
                                 'confirm csrf denied', ip)
    inherit, err = _approverInheritance(approver)
    if err:
        return _confirmError(err, 403, (approver or {}).get('name') or '',
                             'approver inheritance malformed id=%s'
                             % (approver or {}).get('id'), ip)
    with _lock:
        store = _prune(_load())
        entry = store.get(_hash(code))
        if not entry or entry.get('status') != 'pending':
            return jsonify({'error': '链接无效、已过期或已确认'}), 404
        name = entry['name']
        if not short or not hmac.compare_digest(short, entry['shortCode']):
            return _confirmError('短码不一致, 拒绝审批', 403, name,
                                 'shortCode mismatch approverId=%s'
                                 % (approver or {}).get('id', 'owner'), ip)
        if approver and (
                (entry.get('requesterTokenId') and
                 entry['requesterTokenId'] == str(approver.get('id') or '')) or
                (entry.get('requesterLead') and
                 entry['requesterLead'] == str(approver.get('lead') or ''))):
            return _confirmError('不能自批自己的 CLI 登录申请', 403, name,
                                 'self-approve denied approverId=%s approverLead=%s'
                                 % (approver.get('id'), approver.get('lead')), ip)
        if approver and _rateLimited('approve', str(approver.get('id')),
                                     APPROVE_MAX_PER_TOKEN, APPROVE_WINDOW_SEC):
            return _confirmError('审批配额已达上限, 稍后再试', 429, name,
                                 'approve quota approverId=%s' % approver.get('id'), ip)
        rebind = _parseBool(body.get('rebind') if 'rebind' in body
                            else request.form.get('rebind'))
        if rebind is None:
            return _confirmError('rebind 参数非法', 400, name,
                                 'rebind bool malformed', ip)
        lead = None
        revoked = []
        if rebind:
            if name == 'cli-agent':
                return _confirmError('默认名 cli-agent 不能重绑, 请用明确名字申请',
                                     403, name, 'rebind default name denied', ip)
            lead = leads_store.findByName(name)
            if lead is None:
                return _confirmError('重绑目标不存在: %s' % name, 404, name,
                                     'rebind target not found', ip)
            if lead.get('kind') != 'external' or lead.get('status') != 'active':
                return _confirmError('只能重绑 external+active 主管', 403, name,
                                     'rebind target kind/status denied lead=%s'
                                     % lead.get('id'), ip)
            if approver:
                if str(approver.get('lead') or '') == str(lead.get('id')):
                    return _confirmError('不能重绑自身主管', 403, name,
                                         'rebind self lead denied', ip)
                root = [t for t in config.getAgentTokens()
                        if str(t.get('lead') or '') == str(lead.get('id'))
                        and t.get('canApproveCliLogin', True) is True]
                if root:
                    return _confirmError('绑有根审批 token 的主管只能主人网页会话重绑',
                                         403, name,
                                         'rebind root-token lead denied lead=%s'
                                         % lead.get('id'), ip)
        else:
            lead, lead_err = leads_store.create(name, kind='external')
            if lead_err:
                return jsonify({'error': lead_err + '；重绑已有主管请审批时加 rebind'}), 400
        token = 'dk_' + secrets.token_urlsafe(32)
        row = {'id': secrets.token_hex(8), 'name': name,
               'tokenHash': tokenHash(token),
               'lead': (lead or {}).get('id') or ''}
        row.update(inherit)
        if rebind:
            known = {str(x.get('id')) for x in leads_store.list()}
            remove = [t.get('id') for t in config.getAgentTokens()
                      if str(t.get('lead') or '') == str(lead.get('id'))
                      or (str(t.get('name') or '') == name
                          and bool(str(t.get('lead') or ''))
                          and str(t.get('lead') or '') not in known)]
            revoked = config.replaceAgentTokens(remove, row)
        else:
            config.appendAgentToken(row)
        from modules.federation.ws import load_identity
        entry.update({'status': 'confirmed',
                      'lead': row['lead'],
                      'instanceId': load_identity().get('hubId') or '',
                      'instanceName': config.getBrandName()})
        entry.pop('token', None)    # 明文 token 不落盘, 只存内存
        store[_hash(code)] = entry
        _save(store)
        _issued[_hash(code)] = (token, entry['expiresAt'])
    _audit(name, 'ok',
           '已确认 approverId=%s approverLead=%s issuedTokenId=%s scopes=%s '
           'canApproveCliLogin=%s rebind=%s revokedTokenIds=%s' % (
               (approver or {}).get('id', 'owner-session'),
               (approver or {}).get('lead', ''), row['id'],
               ','.join(row['scopes']), row['canApproveCliLogin'], rebind,
               ','.join(revoked)), ip)
    if request.is_json:
        return jsonify({'ok': True, 'status': 'confirmed', 'name': name,
                        'lead': row['lead'], 'issuedTokenId': row['id'], 'rebind': rebind,
                        'revokedTokenIds': revoked})
    return '<h1>已确认</h1><p>回到 CLI, 登录会自动完成。</p>'


@blueprint.route('/api/agent/cli/login/poll', methods=['POST'])
def login_poll():
    ip = clientIp(request)
    if _rateLimited('poll', ip, POLL_MAX_PER_IP, START_WINDOW_SEC):
        return jsonify({'error': '尝试次数过多, 请稍后再试'}), 429
    body = request.get_json(silent=True) or {}
    code = str(body.get('code') or '')
    secret = str(body.get('pollSecret') or '')
    with _lock:
        store = _prune(_load())
        entry = store.get(_hash(code))
        if not entry:
            return jsonify({'error': '链接无效或已过期'}), 404
        expected = str(entry.get('pollSecretHash') or '')
        if not expected or not secret or not hmac.compare_digest(
                expected, _hash(secret)):
            _audit(entry.get('name') or '', 'deny',
                   'pollSecret mismatch', ip)
            return jsonify({'error': 'pollSecret 不一致'}), 403
        if entry.get('status') != 'confirmed':
            return jsonify({'status': 'pending'})
        issued = _issued.pop(_hash(code), None)
        result = {'status': 'confirmed',
                  'lead': entry.get('lead'), 'name': entry.get('name'),
                  'instanceId': entry.get('instanceId'),
                  'instanceName': entry.get('instanceName')}
        del store[_hash(code)]          # 用后即焚
        _save(store)
        if not issued:
            return jsonify({'error': '令牌已失效, 请重新登录'}), 410
        result['token'] = issued[0]
    return jsonify(result)
