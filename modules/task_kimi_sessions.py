# -*- coding: utf-8 -*-
"""接手候选列表：GET /api/tasks/kimi-sessions（批次 G1 从 tasks_api 拆出腾预算）。

已存在的 Kimi CLI 会话（第二轮反馈 §2.3）：智能体挑接手候选。
?node=<节点>：代理远端 node 的 /api/kimi-sessions（R4-7）；
node 是联邦成员时代理成员的同名查询（agent_federation，反馈 1a847632），
未指定或 local 时列本机 kimi 会话。
"""
import logging
import os

from flask import Blueprint, g, jsonify, request

from modules import agent_nodes, events
from modules import kimi_acp

blueprint = Blueprint('task_kimi_sessions', __name__)
log = logging.getLogger('tasks')


@blueprint.route('/api/tasks/kimi-sessions')
def listKimiSessions():
    cwd = (request.args.get('cwd') or '').strip()
    try:
        limit = int(request.args.get('limit') or 30)
        offset = int(request.args.get('offset') or 0)
    except ValueError:
        limit, offset = 30, 0
    # title/lastPrompt 仅主人会话可显式 includeText=1 查看 (隐私反馈)
    include_text = (request.args.get('includeText') == '1'
                    and not getattr(g, 'agentTokenName', ''))
    node = (request.args.get('node') or '').strip()
    if not node and os.name == 'nt' and cwd.startswith('/'):
        # 反馈 85609d7b：Windows 中枢收到 POSIX 路径却没带 node——静默查本机
        # 只会返回 0 条，调用方误以为会话不存在。直接点明要带执行点。
        return jsonify({'error': 'cwd 是远端路径，需带 node=<执行点> 才能查远端会话',
                        'nodes': agent_nodes.listNodeNames()}), 400
    if node and node != 'local':
        target = agent_nodes.findNode(node)
        if target is None:
            from modules.agent_federation import sessionsViaMember
            fed = sessionsViaMember(node, cwd, limit, offset, include_text)
            if fed is not None:
                return fed
            return jsonify({'error': '节点不存在', 'nodes': agent_nodes.listNodeNames()}), 404
        from urllib.parse import quote
        try:
            status, data = agent_nodes.nodeRequest(
                target, 'GET',
                '/api/kimi-sessions?cwd=%s&limit=%d&offset=%d%s' % (quote(cwd), limit, offset, '&includeText=1' if include_text else ''),
                timeout=120)
        except Exception as e:
            # 隧道瞬断等传输错误：502 JSON 让调用方可重试，不再 500
            return jsonify({'error': '节点请求失败: %s' % str(e)[:200],
                            'node': node}), 502
        if status != 200:
            return jsonify({'error': (data or {}).get('error') or 'HTTP %s' % status,
                            'node': node}), 502
        items = data.get('sessions') or []
    else:
        try:
            items = kimi_acp.listSessions(limit=limit, cwd=cwd or None,
                                          offset=offset,
                                          include_text=include_text)
        except RuntimeError as e:
            return jsonify({'error': str(e)}), 502
    tokenName = getattr(g, 'agentTokenName', '')
    if tokenName:
        events.log('agent.task.kimilist', tokenName, 'ok',
                   'node=%s cwd=%s' % (node or '-', cwd or '-'), request.remote_addr)
    return jsonify({'sessions': items, 'node': node,
                    'hint': 'POST /api/tasks {"kimiSessionId": "<id>", '
                            '"node": "<执行点>", "cwd": "<目录>"} '
                            '接手（默认 fork 副本，不干扰原会话）'})
