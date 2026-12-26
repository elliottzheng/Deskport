# -*- coding: utf-8 -*-
"""应用设置：收件箱、多机联邦、执行点、登录设备与上传目标。"""
import os
import re
import secrets
import socket
from urllib.parse import quote, urlparse

import requests

from flask import Blueprint, jsonify, request

import config
from modules import agent_node_deploy, device_auth, events, sensitive_values, ssh_hosts
from modules.federation import core as federation, transport as fed_transport, write as federation_write
blueprint = Blueprint('settings', __name__)
agent_node_deploy.register(blueprint)

MAX_DIRS = 20
MAX_BRAND = 24
MAX_REMOTES = 20
TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
REMOTE_ID_RE = re.compile(r'^[a-z0-9_-]{1,20}$')

@blueprint.route('/api/settings/brand', methods=['GET'])
def getBrandSettings():
    return jsonify({'name': config.getBrandName()})

@blueprint.route('/api/settings/brand', methods=['POST'])
def setBrandSettings():
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name or len(name) > MAX_BRAND:
        return jsonify({'error': '品牌名需为 1-%d 个字符' % MAX_BRAND}), 400
    if any(c in name for c in '<>"\'') or any(c in name for c in '\r\n\t'):
        return jsonify({'error': '品牌名不能包含 < > " \' 或换行'}), 400
    config.setBrandName(name)
    return jsonify({'ok': True, 'name': name})

@blueprint.route('/api/settings/inbox', methods=['GET'])
def getInboxSettings():
    cfg = config.load()
    dirs = [p for p in (cfg.get('inboxDirs') or []) if isinstance(p, str) and p]
    return jsonify({
        'enabled': config.isInboxEnabled(),
        'dirs': dirs,
        'defaults': config.defaultInboxDirs(),
        'home': os.path.expanduser('~'),
    })

@blueprint.route('/api/settings/inbox', methods=['POST'])
def setInboxSettings():
    data = request.get_json(force=True, silent=True) or {}
    enabled = bool(data.get('enabled'))
    raw = data.get('dirs') or []
    if not isinstance(raw, list):
        return jsonify({'error': 'dirs 必须是数组'}), 400
    if len(raw) > MAX_DIRS:
        return jsonify({'error': '最多 %d 个目录' % MAX_DIRS}), 400
    dirs = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        path = os.path.abspath(os.path.expanduser(item.strip()))
        if not os.path.isdir(path):
            return jsonify({'error': '目录不存在: %s' % item}), 400
        if path not in dirs:
            dirs.append(path)
    config.setInboxSettings(enabled, dirs)
    return jsonify({'ok': True, 'enabled': enabled, 'dirs': dirs})


@blueprint.route('/api/settings/federation', methods=['GET'])
def federationSettings():
    return jsonify({
        'token': config.getFederationToken(),
        'remotes': config.getRemotes(),
        'machines': federation.machineOptions(),
        # 文件页的成员选项: 只含开了 files 策略的远端 (不含 token)
        'fileMachines': federation.fileMachines(),
        # 各远端当前广播、且本机策略允许的外部应用 (设置页提示白名单可填什么)
        'discoveredApps': [
            {'remoteId': a['remoteId'], 'appId': a['appId'],
             'label': a.get('label') or '', 'prefix': a.get('prefix') or ''}
            for a in federation.discoveredExternalApps()
        ],
        # 「加入联邦」表单的预填建议：主机名滑成合法成员 id（可改）
        'hostHint': re.sub(r'[^a-z0-9_-]+', '-', socket.gethostname().lower()).strip('-')[:20],
        # 成员端写根白名单: 归一化后的生效值 (空 = 联邦写一律拒绝)
        'roots': federation_write.roots(),
        'maxRoots': federation_write.MAX_ROOTS,
        # 一键完全文件访问（不等同于空根：空根一律拒绝，这个是全放开）
        'allowAllWrite': federation_write.allowAllWrite(),
    })


@blueprint.route('/api/settings/federation/token', methods=['POST'])
def setFederationToken():
    data = request.get_json(force=True, silent=True) or {}
    token = (data.get('token') or '').strip()
    if token and not TOKEN_RE.match(token):
        return jsonify({'error': '令牌需为 8-64 位字母、数字、- 或 _'}), 400
    config.setFederationToken(token)
    return jsonify({'ok': True, 'token': token})


@blueprint.route('/api/settings/federation/remotes', methods=['POST'])
def setRemotes():
    data = request.get_json(force=True, silent=True) or {}
    raw = data.get('remotes')
    if not isinstance(raw, list):
        return jsonify({'error': 'remotes 必须是数组'}), 400
    if len(raw) > MAX_REMOTES:
        return jsonify({'error': '最多 %d 台远端' % MAX_REMOTES}), 400
    cleaned, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        rid = str(item.get('id') or '').strip().lower()
        name = str(item.get('name') or '').strip()
        base = str(item.get('base') or '').strip().rstrip('/')
        token = str(item.get('token') or '').strip()
        if not REMOTE_ID_RE.match(rid) or rid in seen:
            return jsonify({'error': 'id 需为 1-20 位小写字母/数字/-/_ 且不重复: %r' % rid}), 400
        if not name or len(name) > 24:
            return jsonify({'error': '名称需为 1-24 个字符'}), 400
        transport = fed_transport.transport_name(item)
        public_key = str(item.get('publicKey') or '')
        if (transport == 'pull' or base) and not base.startswith(('http://', 'https://')):
            return jsonify({'error': '地址需以 http:// 或 https:// 开头（WS 成员可空）: %s' % base}), 400
        if token and len(token) > 128:
            return jsonify({'error': '令牌过长'}), 400
        # 消费策略 (见 config.getRemotes): terminal 缺省 true; apps 白名单缺省 [];
        # files 缺省 false (浏览成员文件比接终端更敏感, 显式开启)
        terminal = item.get('terminal', True)
        if not isinstance(terminal, bool):
            return jsonify({'error': 'terminal 需为布尔'}), 400
        files = item.get('files', False)
        if not isinstance(files, bool):
            return jsonify({'error': 'files 需为布尔'}), 400
        filesWrite = item.get('filesWrite', False)
        if not isinstance(filesWrite, bool):
            return jsonify({'error': 'filesWrite 需为布尔'}), 400
        # filesWrite 依赖 files：未接文件就不可能有写权限，落盘前归一，
        # 免得页面出现「勾着但灰掉 + 徽标说未接文件」的矛盾态。
        filesWrite = files and filesWrite
        apps = item.get('apps', [])
        if not isinstance(apps, list) or len(apps) > 20 or \
                any(not isinstance(a, str) or not a.strip() or len(a) > 40 for a in apps):
            return jsonify({'error': 'apps 需为 ≤20 个非空短字符串的白名单'}), 400
        # 批次 P：该执行点的并发 running 上限；缺省/不写 = 继承 config.taskMaxRunning
        maxRunning = item.get('maxRunning')
        if maxRunning is not None and (isinstance(maxRunning, bool)
                                       or not isinstance(maxRunning, int)
                                       or maxRunning < 0):
            return jsonify({'error': 'remotes 的 maxRunning 需为整数 ≥0'
                                      '（0=不限；缺省继承 taskMaxRunning）: %r'
                                      % (maxRunning,)}), 400
        cleaned.append({'id': rid, 'name': name, 'base': base,
                        'token': '' if fed_transport.is_ws(transport) else token,
                        'transport': transport, 'publicKey': public_key,
                        'terminal': terminal, 'files': files,
                        'filesWrite': filesWrite,
                        'apps': [a.strip() for a in apps],
                        'maxRunning': maxRunning})
        seen.add(rid)
    config.setRemotes(cleaned)
    return jsonify({'ok': True, 'remotes': cleaned,
                    'machines': federation.machineOptions()})


@blueprint.route('/api/settings/federation/roots', methods=['POST'])
def setFederationRoots():
    """成员端写根白名单：全量替换，逐项 normalizePath 校验（非法 400 且不落盘）。"""
    data = request.get_json(force=True, silent=True) or {}
    allowAll = data.get('allowAll')
    if allowAll is not None and not isinstance(allowAll, bool):
        return jsonify({'error': 'allowAll 需为布尔'}), 400
    raw = data.get('roots')
    if raw is None and allowAll is not None:
        raw = config.load().get('federationRoots') or []      # 只改开关，不动列表
    if not isinstance(raw, list):
        return jsonify({'error': 'roots 必须是数组'}), 400
    if len(raw) > federation_write.MAX_ROOTS:
        return jsonify({'error': '最多 %d 个目录' % federation_write.MAX_ROOTS}), 400
    cleaned = []
    for idx, item in enumerate(raw, 1):
        if not isinstance(item, str) or not item.strip():
            return jsonify({'error': '第 %d 项不是非空字符串' % idx}), 400
        root = federation_write.normalizePath(item)
        if not root:
            return jsonify({'error': '第 %d 项不是合法的绝对路径（相对路径 / .. / '
                                     '盘符相对 / 设备路径一律拒绝）: %s'
                                     % (idx, item.strip()[:200])}), 400
        if federation_write.isExistingFile(root):
            return jsonify({'error': '第 %d 项是文件，不是目录（可写目录必须指向目录）: %s'
                                     % (idx, root[:200])}), 400
        if root not in cleaned:
            cleaned.append(root)
    config.setFederationRoots(cleaned)
    if allowAll is not None:
        federation_write.setAllowAllWrite(allowAll)
    state = 'allowAll' if federation_write.allowAllWrite() else 'roots'
    events.log('settings.federationRoots', '', 'ok',
               '%s roots=%d' % (state, len(cleaned)), request.remote_addr)
    return jsonify({'ok': True, 'roots': federation_write.roots(),
                    'allowAllWrite': federation_write.allowAllWrite(),
                    'maxRoots': federation_write.MAX_ROOTS})


@blueprint.route('/api/settings/federation/grant-full-access', methods=['POST'])
def grantFullAccess():
    """一键完全访问：本机侧开浏览+写，成员侧也打开它的「完全文件访问」。

    主人 11-17 的原话是「联邦要可以一键开启完全文件访问权限」——只放开中枢
    这一层没用（成员端空根仍 403），还要人跑到那台机器的设置页勾一次。这里
    用成员令牌把两步一起做掉；成员的 allowAll 是**整机**口径，会对所有连它的
    中枢生效，所以响应里如实回传成员侧状态，别让人以为只是这一对机器的事。
    """
    data = request.get_json(silent=True) or {}
    mid = str(data.get('id') or '').strip()
    remote = federation.findRemote(mid) if mid else None
    if not remote:
        return jsonify({'error': '联邦成员不存在: %s' % (mid or '(空)')}), 404
    revoke = data.get('allow') is False

    # 1) 本机侧: 该远端的 files / filesWrite（服务器直接落盘，不靠前端保存按钮）
    remotes = [dict(r) for r in config.getRemotes()]
    for r in remotes:
        if r.get('id') == mid:
            r['files'] = not revoke
            r['filesWrite'] = not revoke
    config.setRemotes(remotes)

    # 2) 成员侧: 一键开关（令牌在 authGuard 里是全权身份）
    try:
        resp = requests.post(remote['base'] + '/api/settings/federation/roots',
                             headers={'X-Deskport-Token': remote['token'],
                                      'X-Deskport-From': quote(config.getBrandName(), safe='')},
                             json={'allowAll': not revoke}, timeout=8)
        member = resp.json() if resp.headers.get('Content-Type', '').startswith('application/json') else {}
        code = resp.status_code
    except (requests.RequestException, ValueError) as exc:
        events.log('settings.federation.grant', remote['name'], 'fail',
                   'grant %s: %s' % ('on' if not revoke else 'off', exc),
                   request.remote_addr or '')
        return jsonify({'error': '本机已放开，但成员不可达: %s' % exc,
                        'local': not revoke, 'member': None}), 502
    ok = code < 300
    events.log('settings.federation.grant', remote['name'], 'ok' if ok else str(code),
               'grant=%s member=%s' % (not revoke, member.get('allowAllWrite')),
               request.remote_addr or '')
    return jsonify({'ok': ok, 'allow': not revoke,
                    'local': {'files': not revoke, 'filesWrite': not revoke},
                    'member': member, 'memberCode': code,
                    'error': None if ok else (member.get('error') or '成员拒绝')})


# ---------------------------------------------------------------- 执行点
# agentNodes 是远端 node 的注册表；本机 node 只读。令牌只写不读，管理面
# 响应一律用 _publicAgentNode，测试错误也显式替换当前令牌后再脱敏。

AGENT_NODE_NAME_MAX = 24
AGENT_NODE_CTRL_RE = re.compile(r'[\x00-\x1f\x7f]')


def _sshHostOptions():
    return [{'id': str(h.get('id') or ''), 'name': str(h.get('name') or '')}
            for h in ssh_hosts.repo.all() if h.get('id')]


def _findSshHost(via):
    for host in ssh_hosts.repo.all():
        if str(host.get('id') or '') == via:
            return host
    wanted = via.lower()
    for host in ssh_hosts.repo.all():
        if str(host.get('name') or '').strip().lower() == wanted:
            return host
    return None


def _publicAgentNode(node):
    return {'name': str(node.get('name') or ''),
            'url': str(node.get('url') or ''),
            'via': str(node.get('via') or ''),
            'remote': str(node.get('remote') or ''),
            'models': list(node.get('models') or []),
            'model': str(node.get('model') or ''),
            'maxRunning': node.get('maxRunning'),
            'tokenSet': bool(node.get('token'))}


def _agentNodeSettings():
    local = config.getLocalAgentNode()
    return {'nodes': [_publicAgentNode(n) for n in config.getAgentNodes()],
            'local': _publicAgentNode(local) if local is not None else None,
            'machines': _sshHostOptions()}


def _agentNodeText(value, label):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError('%s需为字符串' % label)
    return value.strip()


def _cleanAgentNode(data, current=None, requireName=False, requireUrl=False):
    if not isinstance(data, dict):
        raise ValueError('请求体必须是对象')
    if current is None or 'name' in data:
        rawName = data.get('name') or ''
        if not isinstance(rawName, str):
            raise ValueError('名称需为字符串')
        if AGENT_NODE_CTRL_RE.search(rawName):
            raise ValueError('名称不能含控制字符')
        name = rawName.strip()
        if not name and (requireName or current is not None):
            raise ValueError('名称需为 1-%d 个字符' % AGENT_NODE_NAME_MAX)
    else:
        name = current['name']
    if len(name) > AGENT_NODE_NAME_MAX:
        raise ValueError('名称需为 1-%d 个字符' % AGENT_NODE_NAME_MAX)

    if current is None or 'url' in data:
        url = _agentNodeText(data.get('url'), '地址')
        if not url:
            raise ValueError('地址不能为空')
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc \
                or any(c.isspace() for c in url):
            raise ValueError('地址需为完整的 http:// 或 https:// URL')
    else:
        url = current['url']

    via = _agentNodeText(data.get('via'), 'via') \
        if current is None or 'via' in data else current['via']
    if via and _findSshHost(via) is None:
        raise ValueError('via 必须是当前 SSH 主机库存在的 id 或名称: %s' % via)
    remote = _agentNodeText(data.get('remote'), 'remote') \
        if current is None or 'remote' in data else current['remote']
    if remote:
        host, sep, port = remote.rpartition(':')
        if not sep or not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError('remote 需为 host:port（端口 1-65535）')

    token = current.get('token', '') if current is not None else ''
    if 'token' in data:
        rawToken = data.get('token')
        if rawToken is None:
            rawToken = ''
        if not isinstance(rawToken, str):
            raise ValueError('token 需为字符串')
        if rawToken.strip():
            token = rawToken

    rawModels = data.get('models', current.get('models', []) if current else [])
    if rawModels is None:
        rawModels = []
    if not isinstance(rawModels, list) \
            or any(not isinstance(m, str) for m in rawModels):
        raise ValueError('models 需为字符串数组')
    models = []
    for item in rawModels:
        text = item.strip()
        if text and text not in models:
            models.append(text)
    model = _agentNodeText(data.get('model'), 'model') \
        if current is None or 'model' in data else current['model']

    rawMax = data.get('maxRunning', current.get('maxRunning') if current else None)
    if rawMax is None or rawMax == '':
        maxRunning = None
    elif isinstance(rawMax, bool) or not isinstance(rawMax, int) or rawMax < 0:
        raise ValueError('maxRunning 需为整数 ≥0 或空（0=不限）')
    else:
        maxRunning = rawMax
    return {'name': name, 'url': url, 'token': token, 'via': via,
            'remote': remote, 'models': models, 'model': model,
            'maxRunning': maxRunning}


def _agentNodeDuplicated(nodes, name, exceptName=None):
    return any(n['name'] == name and n['name'] != exceptName for n in nodes)


def _agentNodeReservedName(name):
    return str(name or '').strip().lower() == 'local'


def _safeAgentNodeError(error, node):
    text = str(error)
    token = str(node.get('token') or '')
    if token:
        text = text.replace(token, '<redacted:agentNodes.%s.token>'
                            % (node.get('name') or '?'))
    return sensitive_values.redactText(text)


@blueprint.route('/api/settings/agent-nodes', methods=['GET'])
def getAgentNodeSettings():
    return jsonify(_agentNodeSettings())


@blueprint.route('/api/settings/agent-nodes', methods=['POST'])
def createAgentNode():
    data = request.get_json(force=True, silent=True) or {}
    try:
        node = _cleanAgentNode(data, requireName=True, requireUrl=True)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    nodes = config.getAgentNodes()
    if _agentNodeReservedName(node['name']):
        return jsonify({'error': '执行点名称不能使用本机保留名: local'}), 409
    if _agentNodeDuplicated(nodes, node['name']):
        return jsonify({'error': '执行点名称重复: %s' % node['name']}), 409
    nodes.append(node)
    config.setAgentNodes(nodes)
    sensitive_values.invalidate()
    return jsonify({'ok': True, 'node': _publicAgentNode(node)})


@blueprint.route('/api/settings/agent-nodes/test', methods=['POST'])
def testAgentNode():
    from modules import agent_nodes
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是对象'}), 400
    try:
        name = _agentNodeText(data.get('name'), '名称')
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    saved = agent_nodes.findNode(name) if name else None
    explicit = any(k in data for k in ('url', 'token', 'via', 'remote'))
    if name and saved is None and not explicit:
        return jsonify({'error': '执行点不存在: %s' % name}), 404
    if not explicit and saved is None:
        return jsonify({'error': '请提供已保存执行点名称或完整连接参数'}), 400
    try:
        node = _cleanAgentNode(data, current=saved, requireUrl=True) \
            if explicit else dict(saved)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    try:
        status, health = agent_nodes.nodeRequest(node, 'GET', '/health', timeout=8, retry=False)
    except Exception as exc:
        return jsonify({'ok': False, 'models': [], 'defaultModel': '',
                        'modelCount': 0, 'os': '', 'shells': [],
                        'defaultCwd': '', 'error': _safeAgentNodeError(exc, node)})
    health = health if isinstance(health, dict) else {}
    rawModels = health.get('models')
    models = [str(m) for m in rawModels if isinstance(m, str)] \
        if isinstance(rawModels, list) else []
    rawShells = health.get('shells')
    shells = [str(s) for s in rawShells if isinstance(s, str)] \
        if isinstance(rawShells, list) else []
    ok = status == 200
    error = None
    if not ok:
        detail = str(health.get('error') or '')
        error = '节点返回 HTTP %s%s' % (status, ': ' + detail if detail else '')
        error = _safeAgentNodeError(error, node)
    return jsonify({'ok': ok, 'models': models,
                    'defaultModel': str(health.get('defaultModel') or ''),
                    'modelCount': len(models), 'os': str(health.get('os') or ''),
                    'shells': shells, 'defaultCwd': str(health.get('defaultCwd') or ''),
                    'error': error})


@blueprint.route('/api/settings/agent-nodes/<path:name>', methods=['PUT', 'PATCH'])
def updateAgentNode(name):
    data = request.get_json(force=True, silent=True) or {}
    nodes = config.getAgentNodes()
    current = next((n for n in nodes if n['name'] == name), None)
    if current is None:
        return jsonify({'error': '执行点不存在: %s' % name}), 404
    try:
        node = _cleanAgentNode(data, current=current)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if _agentNodeReservedName(node['name']):
        return jsonify({'error': '执行点名称不能使用本机保留名: local'}), 409
    if _agentNodeDuplicated(nodes, node['name'], exceptName=current['name']):
        return jsonify({'error': '执行点名称重复: %s' % node['name']}), 409
    nodes[nodes.index(current)] = node
    config.setAgentNodes(nodes)
    sensitive_values.invalidate()
    return jsonify({'ok': True, 'node': _publicAgentNode(node)})


@blueprint.route('/api/settings/agent-nodes/<path:name>', methods=['DELETE'])
def deleteAgentNode(name):
    nodes = config.getAgentNodes()
    current = next((n for n in nodes if n['name'] == name), None)
    if current is None:
        return jsonify({'error': '执行点不存在: %s' % name}), 404
    config.setAgentNodes([n for n in nodes if n['name'] != name])
    sensitive_values.invalidate()
    return jsonify({'ok': True})


# ---------------------------------------------------------------- 登录设备
# 设备令牌(App 密码换发, 仅 upload)的签发/自吊销在 modules/device_auth.py;
# 这里是设置页的管理面: 列表(无哈希, 令牌签发后永不回显)与按 id 吊销。

@blueprint.route('/api/settings/devices', methods=['GET'])
def listDevices():
    return jsonify({'devices': device_auth.publicDevices()})


@blueprint.route('/api/settings/devices/revoke', methods=['POST'])
def revokeDevice():
    data = request.get_json(force=True, silent=True) or {}
    name = device_auth.revokeById(data.get('id'))
    if name is None:
        return jsonify({'error': '设备不存在'}), 404
    events.log('device.revoke', name, 'ok', '', request.remote_addr)
    return jsonify({'ok': True, 'devices': device_auth.publicDevices()})


# ---------------------------------------------------------------- 上传目标
# 上传目标白名单: 内置 phone(phoneUploadDir) + config uploadTargets。
# 管理面全量替换自定义目标; id 由服务端生成/保留(编辑不改 id, App 已保存
# 的 targets 不失效); path 只留在服务端, 下发 App 的接口只给 id+name。

UPLOAD_TARGET_ID_RE = re.compile(r'^[a-z0-9_-]{1,20}$')
BAD_NAME_CHARS = '<>"\'\r\n\t'
MAX_UPLOAD_TARGETS = 20   # 含内置 phone


@blueprint.route('/api/settings/uploadTargets', methods=['GET'])
def uploadTargetsSettings():
    return jsonify({'targets': config.getUploadTargets(),
                    'builtinId': config.UPLOAD_TARGET_BUILTIN_ID})


@blueprint.route('/api/settings/uploadTargets', methods=['POST'])
def setUploadTargetsSettings():
    data = request.get_json(force=True, silent=True) or {}
    raw = data.get('targets')
    if not isinstance(raw, list):
        return jsonify({'error': 'targets 必须是数组'}), 400
    if len(raw) > MAX_UPLOAD_TARGETS - 1:
        return jsonify({'error': '最多 %d 个自定义目标'
                                 % (MAX_UPLOAD_TARGETS - 1)}), 400
    cleaned, seen, names = [], {'phone'}, set()
    for item in raw:
        if not isinstance(item, dict):
            return jsonify({'error': 'targets 条目必须是对象'}), 400
        tid = str(item.get('id') or '').strip()
        name = str(item.get('name') or '').strip()
        path = os.path.abspath(
            os.path.expanduser(str(item.get('path') or '').strip()))
        if tid == config.UPLOAD_TARGET_BUILTIN_ID:
            continue   # 内置目标由服务端提供, 载荷里忽略
        if tid and (not UPLOAD_TARGET_ID_RE.match(tid) or tid in seen):
            return jsonify({'error': 'id 需为 1-20 位小写字母/数字/-/_ '
                                     '且不重复: %r' % tid}), 400
        if not name or len(name) > 24 or any(c in name for c in BAD_NAME_CHARS):
            return jsonify({'error': '名称需为 1-24 个字符, 不能含 < > " \' '
                                     '或换行'}), 400
        if name in names:
            return jsonify({'error': '目标名称重复: %s' % name}), 400
        if not path or len(path) > 500:
            return jsonify({'error': '目录需为 1-500 个字符的绝对路径'}), 400
        if not os.path.isdir(path):
            return jsonify({'error': '目录不存在: %s' % path}), 400
        if not tid:
            tid = secrets.token_hex(4)
        seen.add(tid)
        names.add(name)
        cleaned.append({'id': tid, 'name': name, 'path': path})
    config.setUploadTargets(cleaned)
    events.log('settings.uploadTargets', '', 'ok',
               'targets=%d' % len(cleaned), request.remote_addr)
    return jsonify({'ok': True, 'targets': config.getUploadTargets(),
                    'builtinId': config.UPLOAD_TARGET_BUILTIN_ID})
