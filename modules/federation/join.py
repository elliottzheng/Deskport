# -*- coding: utf-8 -*-
"""联邦邀请接入（批次 JOIN）：成员主动敲门加入，hub 验码后写进 remotes[]。

拓扑不变：加入只交换一次「成员地址 + 成员令牌」，之后仍是 hub 每 5 秒拉成员
（federation.py），成员不记 hub 地址、没有回连通道。信任锚是一次性邀请码：
- hub 主人在设置页生成（30 分钟、单次使用、重新生成即吊销旧码）；
- 成员设置页填 hub 地址 + 邀请码，本机后端代为敲门。出站调用强制
  trust_env=False 直连——吃 HTTP_PROXY 会让 hub 看到的来源变成代理地址；
- hub 不让成员自己报 IP：成员地址 = 敲门连接的来源（request.remote_addr），
  多网卡机器天然选对。落盘前先探测成员 /api/external-apps（带它提交的令牌），
  探不通如实拒绝——走公网隧道敲门时来源是隧道地址，hub 回连不到成员，
  明确报错不兜底；邀请码不销毁，改走正确地址后可重试。
新成员缺省只接终端；文件/外部应用等消费策略仍由 hub 主人在设置页逐台开启。

端点分两面：
- hub 面（免登录，凭邀请码）：POST /api/federation/join —— 敲门验码与探测落盘；
- 主人面（网页会话）：GET/POST /api/settings/federation/invite —— 生成/查看/吊销；
  POST /api/settings/federation/join —— 成员侧「把本机加入对方联邦」。
路由注册在 federation.bindApp（app.py 是存量超预算文件，不能加行）。
"""
import hmac
import json
import os
import re
import secrets
import threading
import time

import requests
from flask import jsonify, request

import config
from modules import events
from modules.federation import (crypto as fc, transport as fed_transport,
                                ws as federation_ws)
from modules.client_ip import clientIp

INVITE_TTL_SEC = 30 * 60
MAX_REMOTES = 20                    # 与 settings.py 的远端上限一致
REMOTE_ID_RE = re.compile(r'^[a-z0-9_-]{1,20}$')
TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
BAD_NAME_CHARS = '<>"\'\r\n\t'
PROBE_TIMEOUT = 4.0

JOIN_MAX_FAILS = 5                  # 敲门失败限速（无鉴权端点，防暴力猜码）
JOIN_FAIL_WINDOW = 60.0

_lock = threading.Lock()
_joinFails = {}                     # 来源地址 -> [失败时间, ...]


# ---------------------------------------------------------------- 邀请码存取

def _invitePath():
    return config.statePath('federation-invite.json')


def _loadInvite():
    try:
        with open(_invitePath(), encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _saveInvite(data):
    os.makedirs(config.stateDir(), exist_ok=True)
    tmp = _invitePath() + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _invitePath())


def _clearInvite():
    try:
        os.remove(_invitePath())
    except OSError:
        pass


def _public(inv):
    """脱去 issuedAt 后的可展示形态；过期视同不存在。"""
    if not inv:
        return None
    left = int(float(inv.get('expiresAt') or 0) - time.time())
    if left <= 0:
        return None
    return {'code': str(inv.get('code') or ''), 'hint': str(inv.get('hint') or ''),
            'expiresInSec': left}


# ---------------------------------------------------------------- 敲门限速

def _rateLimited(addr):
    now = time.time()
    with _lock:
        fails = [t for t in _joinFails.get(addr, []) if now - t < JOIN_FAIL_WINDOW]
        _joinFails[addr] = fails
        return len(fails) >= JOIN_MAX_FAILS


def _recordFail(addr):
    with _lock:
        _joinFails.setdefault(addr, []).append(time.time())


# ---------------------------------------------------------------- 出站/探测

def _directSession():
    session = requests.Session()
    session.trust_env = False      # 不吃环境代理：来源地址与探测路径都必须直连
    return session


def _probe(base, token):
    """用成员自报的令牌探它的 /api/external-apps。None=通过，字符串=失败原因。"""
    try:
        resp = _directSession().get(base + '/api/external-apps',
                                    headers={'X-Deskport-Token': token},
                                    timeout=PROBE_TIMEOUT)
    except requests.RequestException as exc:
        return ('探测 %s 不可达: %s —— hub 必须能直接回连成员；'
                '若成员是经公网隧道敲的门，请让它改用 hub 的内网/组网地址加入'
                % (base, exc))
    if resp.status_code == 401:
        return '成员返回 401：它提交的本机联邦令牌与它实际配置的不一致'
    if resp.status_code != 200:
        return '成员探测返回 HTTP %d' % resp.status_code
    return None


# ---------------------------------------------------------------- 端点

def join():
    """成员敲门（免登录，凭一次性邀请码）：验码 → 探测 → 并入 remotes[]。"""
    data = request.get_json(force=True, silent=True) or {}
    addr = request.remote_addr or ''
    if not addr:
        return jsonify({'error': '无法识别来源地址'}), 400
    # 限速按真实客户端 IP (反代头受信任才解析); addr 仍是连接来源,
    # pull 成员 base/回连探测必须用它, 不能用 XFF 的公网地址
    rate_key = clientIp(request)
    if _rateLimited(rate_key):
        return jsonify({'error': '尝试次数过多，请稍后再试'}), 429

    code = str(data.get('code') or '')
    with _lock:
        inv = _loadInvite()
    if not inv or not code or not hmac.compare_digest(str(inv.get('code') or ''), code):
        _recordFail(rate_key)
        events.log('federation.join', addr, 'fail', '邀请码无效', addr)
        return jsonify({'error': '邀请码无效'}), 403
    if time.time() > float(inv.get('expiresAt') or 0):
        _recordFail(rate_key)
        events.log('federation.join', addr, 'fail', '邀请码已过期', addr)
        return jsonify({'error': '邀请码已过期，请 hub 主人重新生成'}), 400

    mid = str(data.get('id') or '').strip().lower()
    name = str(data.get('name') or '').strip()
    token = str(data.get('token') or '').strip()
    try:
        port = int(data.get('port'))
    except (TypeError, ValueError):
        port = 0
    if not REMOTE_ID_RE.match(mid):
        return jsonify({'error': '机器 id 需为 1-20 位小写字母/数字/-/_'}), 400
    if not name or len(name) > 24 or any(c in name for c in BAD_NAME_CHARS):
        return jsonify({'error': '名称需为 1-24 个字符, 不能含 < > " \' 或换行'}), 400
    transport = fed_transport.transport_name(data)
    public_key = str(data.get('publicKey') or '')
    if fed_transport.is_ws(transport):
        # WS 成员主动出站连 Hub, 不需要入站可见性/回连探测; 信任锚是
        # 邀请码 + 敲门时登记的 Ed25519 公钥, 之后 hello 验签。
        try:
            if not fc.is_valid_public(fc.b64u_decode(public_key)):
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({'error': 'WS 成员须提交 32 字节 Ed25519 公钥 (publicKey, b64u)'}), 400
    elif not TOKEN_RE.match(token):
        return jsonify({'error': '联邦令牌缺失或格式不对（成员先在自己的设置页设令牌）'}), 400
    if transport == 'pull' and not 0 < port < 65536:
        return jsonify({'error': '端口不合法'}), 400
    host = '[%s]' % addr if ':' in addr else addr
    base = 'http://%s:%d' % (host, port) if port else ''

    probeError = None if fed_transport.is_ws(transport) else _probe(base, token)
    if probeError:
        _recordFail(rate_key)
        events.log('federation.join', addr, 'fail', probeError, addr)
        return jsonify({'error': probeError}), 502

    with _lock:
        remotes = [dict(r) for r in config.getRemotes()]
        entry = next((r for r in remotes if r.get('id') == mid), None)
        updated = entry is not None
        if entry is not None:
            # 防劫持 (P1-4): 禁止邀请码切换 transport / 换钥 (按解码字节比)
            if (entry.get('transport') or 'pull') != transport:
                return jsonify({'error': '成员 %s 已以 %s 登记, 切换 transport'
                                         '请主人先删除该成员再重新加入'
                                         % (mid, entry.get('transport'))}), 409
            def _key_bytes(v):
                try:
                    return fc.b64u_decode(str(v or ''))
                except (ValueError, TypeError):
                    return b''
            if entry.get('publicKey') and _key_bytes(entry['publicKey']) != _key_bytes(public_key):
                return jsonify({'error': '成员 %s 已登记公钥, 换钥请主人先在'
                                         '设置页删除该成员再重新加入' % mid}), 409
            entry['base'] = base
            entry['name'] = name
            entry['token'] = '' if fed_transport.is_ws(transport) else token
            entry['transport'] = transport
            if public_key:
                entry['publicKey'] = public_key
        else:
            if len(remotes) >= MAX_REMOTES:
                return jsonify({'error': 'hub 成员已满（%d 台），请先删一台再接入'
                                         % MAX_REMOTES}), 400
            entry = {'id': mid, 'name': name, 'base': base,
                     'token': '' if fed_transport.is_ws(transport) else token,
                     'transport': transport, 'publicKey': public_key,
                     'terminal': True, 'apps': [], 'files': False,
                     'filesWrite': False, 'models': [], 'model': '',
                     'maxRunning': None}
            remotes.append(entry)
        config.setRemotes(remotes)
        _clearInvite()             # 一次性：成功即销毁（失败不销毁，可重试）
    strategy = {k: entry.get(k) for k in ('terminal', 'apps', 'files', 'filesWrite')}
    events.log('federation.join', name, 'ok',
               'id=%s base=%s updated=%d' % (mid, base, updated), addr)
    return jsonify({'ok': True, 'id': mid, 'base': base, 'updated': updated,
                    'transport': transport,
                    'hubPublic': fc.b64u(federation_ws.hub_public()),
                    'strategy': strategy,
                    'note': '已加入。WS 成员随后主动连 /api/federation/ws；'
                            '缺省只接终端，文件/外部应用由 hub 主人在设置页开启'})


def invite():
    """邀请码管理面（主人会话）：GET 查看有效码，POST 生成 / 吊销。"""
    if request.method == 'GET':
        with _lock:
            cur = _public(_loadInvite())
        return jsonify({'invite': cur})
    data = request.get_json(force=True, silent=True) or {}
    if data.get('revoke'):
        with _lock:
            _clearInvite()
        events.log('federation.invite', '', 'ok', 'revoke', request.remote_addr)
        return jsonify({'ok': True, 'invite': None})
    now = int(time.time())
    inv = {'code': secrets.token_hex(16), 'issuedAt': now,
           'expiresAt': now + INVITE_TTL_SEC,
           'hint': request.host_url.rstrip('/')}
    with _lock:
        _saveInvite(inv)
    events.log('federation.invite', '', 'ok', 'issue ttl=%ds' % INVITE_TTL_SEC,
               request.remote_addr)
    return jsonify({'ok': True, 'invite': _public(inv)})


def joinOut():
    """成员侧「把本机加入对方联邦」：本机后端代主人向 hub 敲门并转述结果。"""
    data = request.get_json(force=True, silent=True) or {}
    hub = str(data.get('hub') or '').strip().rstrip('/')
    code = str(data.get('code') or '').strip()
    mid = str(data.get('id') or '').strip().lower()
    name = str(data.get('name') or '').strip()
    if not hub.startswith(('http://', 'https://')):
        return jsonify({'error': 'hub 地址需以 http:// 或 https:// 开头'}), 400
    if not code:
        return jsonify({'error': '缺少邀请码'}), 400
    if not REMOTE_ID_RE.match(mid):
        return jsonify({'error': '机器 id 需为 1-20 位小写字母/数字/-/_'}), 400
    if not name or len(name) > 24 or any(c in name for c in BAD_NAME_CHARS):
        return jsonify({'error': '名称需为 1-24 个字符, 不能含 < > " \' 或换行'}), 400
    transport = 'pull' if data.get('transport') == 'pull' else 'ws'
    token = config.getFederationToken() if transport == 'pull' else ''
    if transport == 'pull' and not TOKEN_RE.match(token):
        return jsonify({'error': '先在本页设置本机联邦令牌，再加入联邦'}), 400
    port = config.getPort()
    if request.host and request.host.rpartition(':')[2].isdigit():
        port = int(request.host.rpartition(':')[2])   # 主人实际访问本机的端口最可信
    try:
        resp = _directSession().post(hub + '/api/federation/join',
                                     json={'code': code, 'id': mid, 'name': name,
                                           'port': port,
                                           'transport': transport,
                                           **({'token': token} if transport == 'pull' else {}),
                                           'publicKey': federation_ws.load_identity()['public']},
                                     timeout=15)
        body = resp.json() if resp.headers.get('Content-Type', '').startswith(
            'application/json') else {}
    except requests.RequestException as exc:
        events.log('federation.join', hub, 'fail', '敲门不可达: %s' % exc,
                   request.remote_addr or '')
        return jsonify({'error': '敲门失败（hub 不可达）: %s' % exc}), 502
    ok = resp.status_code < 300 and bool(body.get('ok'))
    if ok and body.get('hubPublic'):
        from modules.federation.client import pin_hub_public
        pin_hub_public(body['hubPublic'], mid)
        ident = federation_ws.load_identity()
        ident.update({'hubBase': hub, 'memberName': name, 'memberId': mid})
        federation_ws.save_identity(ident)
        from modules.federation.core import start_member_client
        start_member_client(force=True)   # 加入后立即连 Hub, 不等重启
    events.log('federation.join', name or mid, 'ok' if ok else str(resp.status_code),
               '敲门 %s → %s' % (hub, body.get('base') or body.get('error') or ''),
               request.remote_addr or '')
    return jsonify(body), (200 if ok else resp.status_code)


def _agentInvite():
    from modules.agent_api import requireAgentScope
    agent, err = requireAgentScope()
    if agent is None:
        return err
    return invite()


def _agentJoinOut():
    from modules.agent_api import requireAgentScope
    agent, err = requireAgentScope()
    if agent is None:
        return err
    return joinOut()


def _agentRemoveMember():
    from modules.agent_api import requireAgentScope
    agent, err = requireAgentScope()
    if agent is None:
        return err
    raw_ids = (request.get_json(silent=True) or {}).get('ids') or []
    if not isinstance(raw_ids, list) or any(
            not isinstance(x, str) for x in raw_ids):
        return jsonify({'error': 'ids 必须是字符串数组'}), 400
    ids = set(raw_ids)
    raw = config.load().get('remotes') or []
    kept = [r for r in raw if not (isinstance(r, dict) and r.get('id') in ids)]
    removed = sorted(ids & {r.get('id') for r in raw if isinstance(r, dict)})
    config.setRemotes(kept)
    # 删登记必须同时踢 WS 连接: 否则已删成员的活连接还能收指令/上报,
    # 且 ws_status 仍显示在线 (重连 hello 会因登记已删被拒)。
    from modules.federation.ws_hub import registry
    kicked = [mid for mid in removed if registry().disconnect(mid)]
    if removed:
        events.log('federation.remove-member', ','.join(removed), 'ok',
                   'kicked=%s' % ','.join(kicked), request.remote_addr or '')
    return jsonify({'ok': True, 'removed': removed, 'kicked': kicked,
                    'remaining': [r.get('id') for r in kept if isinstance(r, dict)]})


def register(app):
    app.add_url_rule('/api/federation/join', 'federation-join', join, methods=['POST'])
    app.add_url_rule('/api/agent/federation/invite', 'agent-federation-invite',
                     _agentInvite, methods=['GET', 'POST'])
    app.add_url_rule('/api/agent/federation/join-out', 'agent-federation-join-out',
                     _agentJoinOut, methods=['POST'])
    app.add_url_rule('/api/agent/federation/remove-member', 'agent-federation-remove',
                     _agentRemoveMember, methods=['POST'])
    app.add_url_rule('/api/settings/federation/invite', 'federation-invite',
                     invite, methods=['GET', 'POST'])
    app.add_url_rule('/api/settings/federation/join', 'federation-join-out',
                     joinOut, methods=['POST'])
