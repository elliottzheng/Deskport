# -*- coding: utf-8 -*-
"""直连票据在 agent 面入口的档位判定 (Gemini P1-1, 从 agent_api 拆出
腾行数预算)。auth._ticketGuard 验票后把有效档放 g.directTicketTier,
requireAgentScope 无令牌时走这里: read 打 GET 只读端点, write 不直接
SCOPE_FULL (管理面端点拒), full-scope 全放行。端点分档表在
federation_ws.direct_ticket_allows。"""
from flask import g, jsonify, request

from modules import events


def ticketAgent(scope):
    """返回 (agent, err): 无票据 (None, None) 交回令牌 401 路径;
    票据档位不足 (None, 403 应答); 放行 (合成 agent 条目, None)。
    合成条目 scopes 显式写 direct-ticket:<tier>: 空 scopes 在
    capability 语义里是全权, 绝不能给票据合成条目留空。"""
    tier = getattr(g, 'directTicketTier', '')
    if not tier:
        return None, None
    from modules.federation_ws import direct_ticket_allows
    ok, why, need = direct_ticket_allows(
        tier, request.method, request.path, scope)
    if not ok:
        events.log('agent.scope', getattr(g, 'agentTokenName', ''), 'deny',
                   'ticket tier=%s %s' % (tier, why), request.remote_addr)
        return None, (jsonify({'error': why, 'need': need}), 403)
    return {'name': getattr(g, 'agentTokenName', 'direct-ticket'),
            'kind': 'direct-ticket', 'tier': tier,
            'scopes': ['direct-ticket:' + tier]}, None
