# -*- coding: utf-8 -*-
"""联邦成员的智能体面只读路由（反馈 1a847632）：node=<成员 id/name> 的
sftp list/get、exec/script 与 kimi-sessions 查询由中枢代理到成员机的同名端点。

背景：联邦成员此前只在 /api/tasks/nodes 可见，deskport.py --node <成员> 的
ls/get/exec 与 kimi-sessions?node=<成员> 全部 404——要看一眼成员上某目录里
有谁在干嘛，只能先注册主管再往成员派一个智能体，代价与权限远超「看一眼」。

规则:
    - 成员解析复用 config.getRemotes()（id 或 name 命中，findMember）；
    - 代理统一 requests.Session + trust_env=False 直连（不吃环境代理，
      与 federation_join 同款）；连接超时 8s，exec 读超时按请求自带的
      timeoutSec 顺延（成员照常执行命令，中枢不半路掐断）；
    - 成员应答原样转述（状态码 + JSON 体不改写）；不可达/超时 → 502 +
      原始错误文案（与 federation_join 探测失败同风格，绝不改走别的路）；
    - 成员令牌只进 X-Deskport-Token 请求头，绝不写日志/响应；
      复合节点代理另用成员 agentNodes[].token 调内层 /api/exec；
    - 转发体的 node/host 归一为 'local'：成员机上执行的就是它的本机
      （成员令牌在成员侧 authGuard 是全权身份，与文件浏览同一授权模型）；
    - 写操作（sftp put/delete/mkdir/rename）一期明确不做：403 + 明确文案，
      绝不静默转发（denyWrite）。
"""
import re

import requests
from flask import jsonify, request
from urllib.parse import quote

from modules.task_node import federationNodeParts

import config
CONNECT_TIMEOUT = 8
BASE_READ_TIMEOUT = 8
DEFAULT_EXEC_TIMEOUT = 30
MAX_EXEC_TIMEOUT = 600
MEMBER_ACTIONS = ['exec', 'sftp:list', 'sftp:get', 'kimi-sessions']
AGENT_NODE_ACTIONS = ['task', 'health', 'exec']
SUPPORTED_ACTIONS = MEMBER_ACTIONS


def _memberContext(body, node, member, status=None, supported=None):
    body = dict(body or {})
    body.update({'node': node, 'host': node, 'via': 'federation',
                 'member': member.get('name') or ''})
    if status in (403, 404):
        body['supportedActions'] = list(supported or MEMBER_ACTIONS)
        body['hint'] = ('联邦成员智能体面只读：可用 exec、sftp:list、sftp:get、'
                        'kimi-sessions；写操作请在成员机本机执行')
    return body


def _memberNodeError(node, action, status=404):
    member = findMember(str(node or '').split('/', 1)[0])
    if member is None or '/' not in str(node or ''):
        return None
    body = {'error': '联邦成员内 agent node %s 不支持 %s；请用成员本机节点或任务 API'
                      % (node, action)}
    return jsonify(_memberContext(body, node, member, status,
                                  supported=AGENT_NODE_ACTIONS)), status


def findMember(node):
    """node → 联邦成员条目（config.getRemotes 的 id 或 name 命中）；未命中 None。"""
    wanted = str(node or '').strip()
    if not wanted:
        return None
    remotes = config.getRemotes()
    for item in remotes:            # id 精确优先
        if item['id'] == wanted:
            return item
    matches = [r for r in remotes if r['name'] == wanted]
    from modules.federation.transport import is_ws
    for item in matches:            # 同名多条时 WS 成员优先 (新通道)
        if is_ws(item):
            return item
    return matches[0] if matches else None


def _session():
    session = requests.Session()
    session.trust_env = False      # 不吃环境代理：成员必须直连（同 federation_join）
    return session


def _headers(member):
    """成员调用头：联邦令牌 + 中枢自报身份（成员侧审计记「联邦:<来源>」）。"""
    return {'X-Deskport-Token': member.get('token') or '',
            'X-Deskport-From': quote(config.getBrandName(), safe='')}


def _redact(text, *tokens):
    out = str(text or '')
    for token in tokens:
        if token:
            out = out.replace(str(token), '<redacted>')
    # 502 错误不泄成员拓扑: URL/IP:端口一律脱敏 (反馈 771810e6)
    out = re.sub(r'https?://[^\s/\'"]+', '<member>', out)
    out = re.sub(r'\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b', '<member>', out)
    out = re.sub(r"host='[^']*', port=\d+", "host='<member>'", out)
    return out


def _relay(agent, action, member, method, path, payload=None, readTimeout=None,
           secrets=(), node=''):
    """调成员端点并转述应答；返回 Flask 应答（调用方直接 return）。

    成员业务应答（含错误）原样转发；传输失败（不可达/超时）→ 502 + 原始
    错误文案。审计经 agent_api.auditAgentAction（令牌名前缀），细节不含
    成员令牌。
    """
    from modules.agent_api import auditAgentAction
    from modules.federation.transport import is_ws
    if is_ws(member):
        return _relayWs(agent, action, member, path, payload, node)
    timeout = (CONNECT_TIMEOUT, BASE_READ_TIMEOUT if readTimeout is None
               else BASE_READ_TIMEOUT + readTimeout)
    tokens = (member.get('token'), *secrets)
    from modules.federation.transport import PullTransport
    try:
        status, body = PullTransport(_pullHttp).call(
            member, method, path, payload, timeout)
    except requests.RequestException as exc:
        detail = _redact(exc, *tokens)[:160]
        auditAgentAction(agent, action, member.get('name') or '', 'fail', detail)
        body = {'error': '联邦成员 %s 请求失败: %s'
                         % (member.get('name') or '', detail)}
        return jsonify(_memberContext(body, node, member)), 502
    if not isinstance(body, dict):
        body = {}
    if status != 200:
        detail = _redact(str(body.get('error') or 'HTTP %d' % status),
                         *tokens)
        body['error'] = detail
        auditAgentAction(agent, action, member.get('name') or '', 'fail',
                         ('HTTP %d %s' % (status, detail))[:160])
    else:
        auditAgentAction(agent, action, member.get('name') or '', 'ok', '')
    return jsonify(_memberContext(body, node, member, status)), status


def _pullHttp(member, method, path, payload=None, timeout=20):
    """PullTransport 的 requests 实现: 会话/头/超时元组同旧 _relay,
    传输异常原样抛 RequestException 给 _relay 脱敏转 502。"""
    url = member['base'] + path
    if method == 'GET':
        resp = _session().get(url, headers=_headers(member), timeout=timeout)
    else:
        resp = _session().post(url, json=payload, headers=_headers(member),
                               timeout=timeout)
    try:
        body = resp.json()
    except ValueError:
        body = {}
    return resp.status_code, body if isinstance(body, dict) else {}


_WS_PATHS = {'/api/agent/ssh/exec': ('exec.run', 'exec', 'write'),
             '/api/tasks': ('task.create', 'tasks', 'write')}


def _relayWs(agent, action, member, path, payload, node=''):
    """WS 成员: 经反向通道下发指令, 不回连成员 base。"""
    from modules.agent_api import auditAgentAction
    route = _WS_PATHS.get(path)
    m = re.fullmatch(r'/api/agent/nodes/([^/]+)/exec', path or '')
    if route is None and m:  # 复合节点 XMU/codexmu: exec.run 带 node 下发成员
        from urllib.parse import unquote
        payload = dict(payload or {}, node=unquote(m.group(1)))
        route = ('exec.run', 'exec', 'write')
    if route is None:
        body = {'error': 'WS 联邦成员暂不支持 %s' % path, 'code': 'ws_unsupported'}
        return jsonify(_memberContext(body, node, member, 502)), 502
    ftype, capability, need = route
    from modules.federation.transport import WsTransport
    result = WsTransport().frame_call(
        member, ftype, payload or {}, 'agent-token:%s' % ((agent or {}).get('name') or (agent or {}).get('id') or 'unknown'),
        capability=capability, need=need, timeout=min(max(int((payload or {}).get('timeoutSec') or 120), 10), 3600)
        if str((payload or {}).get('timeoutSec') or '').isdigit() else 120)
    if not isinstance(result, dict):
        result = {'error': '成员响应格式异常', 'code': 502}
    try:
        code = int(result.pop('status', 200))
    except (TypeError, ValueError):
        code = 200
    if result.get('queued') or result.get('code') == 'offline_queued':
        result['code'] = 'offline_queued'
        code = 202
    elif result.get('error') and code == 200:
        code = int(result.get('code') or 502) if str(result.get('code')).isdigit() else 502
    auditAgentAction(agent, action, member.get('name') or '',
                     'ok' if code < 300 else 'fail', 'via ws %s' % ftype)
    return jsonify(_memberContext(result, node, member, code)), code


def _localPayload():
    """转发体：node/host 归一 'local'（成员机上执行的就是它的本机），其余原样。"""
    payload = dict(request.get_json(silent=True) or {})
    payload.pop('host', None)
    payload['node'] = 'local'
    return payload


def execViaMember(agent, node):
    """exec/script 路由：普通成员走本机，复合成员转发到成员内 agent node。"""
    parts = federationNodeParts(node)
    if parts is not None:
        memberName, child = parts
        if not memberName or not child:
            return jsonify({'error': '节点不存在'}), 404
        member = findMember(memberName)
        if member is None:
            return None
        timeoutSec = DEFAULT_EXEC_TIMEOUT
        try:
            timeoutSec = min(max(int((request.get_json(silent=True) or {})
                                     .get('timeoutSec')), 1), MAX_EXEC_TIMEOUT)
        except (TypeError, ValueError):
            pass
        path = '/api/agent/nodes/%s/exec' % quote(child, safe='')
        return _relay(agent, 'agent.exec', member, 'POST', path,
                      dict(request.get_json(silent=True) or {}),
                      readTimeout=timeoutSec, node=node)
    member = findMember(node)
    if member is None:
        return None
    timeoutSec = DEFAULT_EXEC_TIMEOUT
    try:
        timeoutSec = min(max(int((request.get_json(silent=True) or {})
                                 .get('timeoutSec')), 1), MAX_EXEC_TIMEOUT)
    except (TypeError, ValueError):
        pass
    payload = _localPayload()
    response = _relay(agent, 'agent.exec', member, 'POST', '/api/agent/ssh/exec',
                      payload, readTimeout=timeoutSec, node=node)
    if 'scriptB64' in payload and response[1] == 400:
        detail = str((response[0].get_json() or {}).get('error') or '')
        if '缺少 command' in detail:
            body = {'error': '联邦成员 %s 不支持脚本执行（scriptB64）；'
                             '请升级成员或改用 SSH 主机'
                             % (member.get('name') or ''),
                    'code': 'member_script_unsupported'}
            return jsonify(_memberContext(body, node, member)), 502
    return response


def sftpViaMember(agent, node, op):
    """sftp list/get 路由：联邦成员代理同名端点，复合节点给可操作错误。"""
    member = findMember(node)
    if member is None:
        return _memberNodeError(node, 'sftp/' + op)
    return _relay(agent, 'agent.sftp.' + op, member, 'POST',
                  '/api/agent/sftp/' + op, _localPayload(), node=node)


def denyWrite(node, op):
    """写操作一期不代理：联邦成员与复合节点均返回明确能力边界。"""
    member = findMember(node)
    if member is None:
        return _memberNodeError(node, op, status=403)
    body = {'error': '联邦成员智能体面一期只读：%s 不代理到联邦成员'
                     '（写操作请到成员机本机执行）' % op}
    return jsonify(_memberContext(body, node, member, 403)), 403


def sessionsViaMember(node, cwd, limit, offset=0, include_text=False):
    """kimi-sessions 路由：联邦成员代理查询，复合节点给可操作错误。"""
    member = findMember(node)
    if member is None:
        return _memberNodeError(node, 'kimi-sessions')
    return _relay(None, 'agent.task.kimilist', member, 'GET',
                  '/api/tasks/kimi-sessions?cwd=%s&limit=%d&offset=%d%s'
                  % (quote(cwd), limit, offset,
                     '&includeText=1' if include_text else ''),
                  node=node)


def proxyAgentNodeExec(name):
    """成员内 agent node 单发 exec：精确查 agentNodes，沿用节点自己的令牌。"""
    from modules.agent_api import requireAgentScope, parseTimeoutSec, auditAgentAction
    from modules.agent_nodes import nodeRequest
    agent, err = requireAgentScope()
    if agent is None:
        return err
    node = next((item for item in config.getAgentNodes()
                 if item.get('name') == name), None)
    if node is None:
        return jsonify({'error': '节点不存在'}), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体不是合法 JSON'}), 400
    timeoutSec, timeoutErr = parseTimeoutSec(data)
    if timeoutErr:
        return jsonify({'error': timeoutErr}), 400
    command = data.get('command')
    if not isinstance(command, str) or not command.strip():
        return jsonify({'error': '缺少 command'}), 400
    if '\x00' in command:
        return jsonify({'error': 'command 含 NUL 字符'}), 400
    cwd = str(data.get('cwd') or '').strip()
    if len(cwd) > 500:
        return jsonify({'error': 'cwd 过长'}), 400
    payload = {'command': command, 'cwd': cwd, 'timeoutSec': timeoutSec}
    try:
        status, body = nodeRequest(node, 'POST', '/api/exec', payload,
                                   timeout=timeoutSec + 5, retry=False)
    except Exception as exc:
        detail = _redact(exc, node.get('token'), config.getFederationToken())
        auditAgentAction(agent, 'agent.exec', name, 'fail', detail)
        return jsonify({'error': '节点 %s 请求失败: %s' % (name, detail)}), 502
    if status == 200:
        auditAgentAction(agent, 'agent.exec', name, 'ok', command[:160])
    else:
        detail = _redact((body or {}).get('error') or 'HTTP %d' % status,
                         node.get('token'), config.getFederationToken())
        auditAgentAction(agent, 'agent.exec', name, 'fail', detail)
        body = dict(body or {}, error=detail)
    return jsonify(body), status
