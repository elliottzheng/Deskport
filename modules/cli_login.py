# -*- coding: utf-8 -*-
"""CLI 登录链接 (Cloudflare 式): 智能体 `deskport login <url>` 发起,
主人已登录浏览器打开链接核对短码点确认, CLI 轮询换 token+主管+profile。
一次性码 5 分钟过期、用后即焚; 确认页防钓鱼 (显示申请者/短码/scope)。"""
import hashlib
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
from modules.agent_api import agentFromRequest, scopeDenied, tokenHash, SCOPE_FULL
from modules.client_ip import clientIp

blueprint = Blueprint('cli_login', __name__)
_lock = threading.Lock()
TTL_SEC = 300
# login/start 无鉴权 (Gemini P0-2): 按 IP 限速 + 单 IP 待确认上限, 防单
# 来源刷满全局 20 个待确认槽位 DoS 他人登录。窗口/上限与网页登录、
# 联邦敲门同口径 (5/60s)。
START_MAX_PER_IP = 5
START_WINDOW_SEC = 60.0
START_MAX_PENDING_PER_IP = 5
_startAttempts = {}                 # IP -> [发起时间, ...] (滑动窗口)
_startLock = threading.Lock()


def _startRateLimited(ip):
    """记一次发起; 窗口内已达上限返回 True (被拒的不计数, 窗口自然恢复)。"""
    now = time.time()
    with _startLock:
        if len(_startAttempts) > 1024:      # 防多 IP 刷表无界增长
            for key in [k for k, v in _startAttempts.items()
                        if not v or now - v[-1] >= START_WINDOW_SEC]:
                del _startAttempts[key]
        recent = [t for t in _startAttempts.get(ip, [])
                  if now - t < START_WINDOW_SEC]
        if len(recent) >= START_MAX_PER_IP:
            _startAttempts[ip] = recent
            return True
        recent.append(now)
        _startAttempts[ip] = recent
        return False


def _resetForTests():
    """清空 start 限速计数 (仅测试用; 同 device_auth 口径)。"""
    with _startLock:
        _startAttempts.clear()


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
        # os.fchmod 仅 POSIX 有 (Windows 无此属性, Gemini P0-2): 平台守卫,
        # 无 fchmod 时靠下方 os.chmod 兜底, 权限收紧失败不拦登录流程。
        if hasattr(os, 'fchmod'):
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
    return {k: v for k, v in data.items() if v.get('expiresAt', 0) > now}


@blueprint.route('/api/agent/cli/login/start', methods=['POST'])
def login_start():
    data = request.get_json(force=True, silent=True) or {}
    name = str(data.get('name') or 'cli-agent').strip()[:40] or 'cli-agent'
    ip = clientIp(request)   # 反代后真实 IP 限速/待确认上限
    if _startRateLimited(ip):
        events.log('cli.login', name, 'locked', 'start rate limited', ip)
        return jsonify({'error': '尝试次数过多, 请稍后再试'}), 429
    code = secrets.token_urlsafe(24)
    short = '%04d' % secrets.randbelow(10000)
    with _lock:
        store = _prune(_load())
        if len(store) >= 20 or sum(
                1 for v in store.values()
                if v.get('from') == ip) >= START_MAX_PENDING_PER_IP:
            return jsonify({'error': '待确认登录过多, 稍后再试'}), 429
        req = agentFromRequest()
        store[_hash(code)] = {'name': name, 'shortCode': short,
                              'status': 'pending',
                              'expiresAt': time.time() + TTL_SEC,
                              'from': ip,
                              'requesterTokenId': (req or {}).get('id') or ''}
        _save(store)
    events.log('cli.login', name, 'ok', '登录链接已生成', ip)
    return jsonify({'code': code, 'shortCode': short,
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
    return ('<h1>确认 CLI 登录</h1>'
            '<p>申请者: <b>%s</b></p><p>短码: <b>%s</b>（与 CLI 显示一致才确认）</p>'
            '<p>权限: 智能体主管（派任务/exec/文件, 按共享范围）</p>'
            '<form method="post" action="/api/agent/cli/login/confirm">'
            '<input type="hidden" name="code" value="%s">'
            '<button type="submit">确认登录</button></form>'
            % (html.escape(entry['name']), entry['shortCode'],
               html.escape(code, quote=True)))


@blueprint.route('/api/agent/cli/login/confirm', methods=['POST'])
def login_confirm():
    # 主人网页会话 OR 已接入的全权 CLI token 均可审批 (Zheng 2026-12-27);
    # 非全权/设备/票据不行, scope 不扩大, 自批拒绝, 审计记审批者。
    approver = None
    if not session.get('authenticated'):
        approver = agentFromRequest()
        if approver is None or scopeDenied(approver, SCOPE_FULL) is not None:
            return jsonify({'error': '请先登录或用全权 CLI token 审批'}), 401
    code = (request.form.get('code') or
            (request.get_json(silent=True) or {}).get('code') or '')
    with _lock:
        store = _prune(_load())
        entry = store.get(_hash(code))
        if not entry or entry['status'] != 'pending':
            return jsonify({'error': '链接无效、已过期或已确认'}), 404
        if approver and entry.get('requesterTokenId') and \
                entry['requesterTokenId'] == approver.get('id'):
            return jsonify({'error': '不能自批自己的 CLI 登录申请'}), 403
        name = entry['name']
        lead, lead_err = leads_store.create(name, kind='external')
        if lead_err:
            return jsonify({'error': lead_err}), 400
        token = 'dk_' + secrets.token_urlsafe(32)
        tokens = config.getAgentTokens()
        row = {'id': secrets.token_hex(8), 'name': name,
               'tokenHash': tokenHash(token),
               'lead': (lead or {}).get('id') or ''}
        if approver and approver.get('scopes'):
            row['scopes'] = list(approver['scopes'])  # 不扩大审批者 scope
        tokens.append(row)
        config.setAgentTokens(tokens)
        from modules.federation.ws import load_identity
        entry.update({'status': 'confirmed', 'token': token,
                      'lead': (lead or {}).get('id') or '',
                      'instanceId': load_identity().get('hubId') or '',
                      'instanceName': config.getBrandName()})
        store[_hash(code)] = entry
        _save(store)
    events.log('cli.login', name, 'ok', '已确认 approver=%s' % ((approver or {}).get('name') or 'owner-session'), request.remote_addr)
    return '<h1>已确认</h1><p>回到 CLI, 登录会自动完成。</p>'


@blueprint.route('/api/agent/cli/login/poll', methods=['POST'])
def login_poll():
    code = str((request.get_json(silent=True) or {}).get('code') or '')
    with _lock:
        store = _prune(_load())
        entry = store.get(_hash(code))
        if not entry:
            return jsonify({'error': '链接无效或已过期'}), 404
        if entry['status'] != 'confirmed':
            return jsonify({'status': 'pending'})
        result = {'status': 'confirmed', 'token': entry.pop('token'),
                  'lead': entry.get('lead'), 'name': entry.get('name'),
                  'instanceId': entry.get('instanceId'),
                  'instanceName': entry.get('instanceName')}
        del store[_hash(code)]          # 用后即焚
        _save(store)
    return jsonify(result)
