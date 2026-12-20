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
    - 转发体的 node/host 归一为 'local'：成员机上执行的就是它的本机
      （成员令牌在成员侧 authGuard 是全权身份，与文件浏览同一授权模型）；
    - 写操作（sftp put/delete/mkdir/rename）一期明确不做：403 + 明确文案，
      绝不静默转发（denyWrite）。
"""
import requests
from flask import jsonify, request
from urllib.parse import quote

import config

CONNECT_TIMEOUT = 8
BASE_READ_TIMEOUT = 8
DEFAULT_EXEC_TIMEOUT = 30
MAX_EXEC_TIMEOUT = 600


def findMember(node):
    """node → 联邦成员条目（config.getRemotes 的 id 或 name 命中）；未命中 None。"""
    wanted = str(node or '').strip()
    if not wanted:
        return None
    for item in config.getRemotes():
        if item['id'] == wanted or item['name'] == wanted:
            return item
    return None


def _session():
    session = requests.Session()
    session.trust_env = False      # 不吃环境代理：成员必须直连（同 federation_join）
    return session


def _headers(member):
    """成员调用头：联邦令牌 + 中枢自报身份（成员侧审计记「联邦:<来源>」）。"""
    return {'X-Deskport-Token': member.get('token') or '',
            'X-Deskport-From': quote(config.getBrandName(), safe='')}


def _relay(agent, action, member, method, path, payload=None, readTimeout=None):
    """调成员端点并转述应答；返回 Flask 应答（调用方直接 return）。

    成员业务应答（含错误）原样转发；传输失败（不可达/超时）→ 502 + 原始
    错误文案。审计经 agent_api.auditAgentAction（令牌名前缀），细节不含
    成员令牌。
    """
    from modules.agent_api import auditAgentAction
    url = member['base'] + path
    timeout = (CONNECT_TIMEOUT, BASE_READ_TIMEOUT if readTimeout is None
               else BASE_READ_TIMEOUT + readTimeout)
    try:
        if method == 'GET':
            resp = _session().get(url, headers=_headers(member), timeout=timeout)
        else:
            resp = _session().post(url, json=payload, headers=_headers(member),
                                   timeout=timeout)
    except requests.RequestException as exc:
        auditAgentAction(agent, action, member.get('name') or '', 'fail',
                         str(exc)[:160])
        return jsonify({'error': '联邦成员 %s 请求失败: %s'
                               % (member.get('name') or '', exc),
                        'member': member.get('name') or ''}), 502
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200:
        detail = str((body or {}).get('error') or 'HTTP %d' % resp.status_code)
        auditAgentAction(agent, action, member.get('name') or '', 'fail',
                         ('HTTP %d %s' % (resp.status_code, detail))[:160])
    else:
        auditAgentAction(agent, action, member.get('name') or '', 'ok', '')
    return jsonify(body), resp.status_code


def _localPayload():
    """转发体：node/host 归一 'local'（成员机上执行的就是它的本机），其余原样。"""
    payload = dict(request.get_json(silent=True) or {})
    payload.pop('host', None)
    payload['node'] = 'local'
    return payload


def execViaMember(agent, node):
    """exec/script 路由：透传 command 或 scriptB64；旧成员缺脚本入口时明确报错。"""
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
                      payload, readTimeout=timeoutSec)
    if 'scriptB64' in payload and response[1] == 400:
        detail = str((response[0].get_json() or {}).get('error') or '')
        if '缺少 command' in detail:
            return jsonify({'error': '联邦成员 %s 不支持脚本执行（scriptB64），'
                                     '请升级成员或改用 SSH 主机'
                                    % (member.get('name') or ''),
                            'code': 'member_script_unsupported',
                            'member': member.get('name') or ''}), 502
    return response


def sftpViaMember(agent, node, op):
    """sftp list/get 路由：node 是联邦成员 → 代理成员同名端点；否则 None。"""
    member = findMember(node)
    if member is None:
        return None
    return _relay(agent, 'agent.sftp.' + op, member, 'POST',
                  '/api/agent/sftp/' + op, _localPayload())


def denyWrite(node, op):
    """写操作一期不代理：node 是成员 → 403 明确文案；否则 None（调用方走原 404）。"""
    if findMember(node) is None:
        return None
    return jsonify({'error': '联邦成员智能体面一期只读：%s 不代理到联邦成员'
                             '（写操作请到成员机本机执行）' % op}), 403


def sessionsViaMember(node, cwd, limit):
    """kimi-sessions 路由：node 是联邦成员 → 代理成员的同名查询；否则 None。"""
    member = findMember(node)
    if member is None:
        return None
    return _relay(None, 'agent.task.kimilist', member, 'GET',
                  '/api/tasks/kimi-sessions?cwd=%s&limit=%d' % (quote(cwd), limit))
