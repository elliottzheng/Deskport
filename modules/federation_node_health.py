# -*- coding: utf-8 -*-
"""联邦成员执行点查询: pull 走 HTTP, WS 走上报缓存/反向通道。

memberCall 是唯一分发口 (tasks_federation._memberCall 转发):
WS 成员无 HTTP base, 绝不走 HTTP _memberCall——执行点列表优先
消费 hello/nodes.report 缓存, 健康与旧成员现查走 task.call 通道。
"""
import urllib.parse


MEMBER_NODES_TIMEOUT = 4


def memberCall(member, method, path, payload=None, timeout=20,
               http_call=None):
    if member.get('transport') != 'ws':
        return http_call(member, method, path, payload, timeout)
    if str(method).upper() == 'GET' and path.split('?')[0] == '/api/tasks/nodes':
        from modules import federation_report
        nodes = federation_report.cached_nodes(member['id'])
        if nodes is not None:
            return 200, {'nodes': nodes}
    from modules.federation_ws import registry
    result = registry().call(
        member['id'], 'task.call',
        {'method': method, 'path': path, 'body': payload},
        actor='hub-owner', capability='tasks',
        need='read' if str(method).upper() == 'GET' else 'write',
        timeout=timeout)
    if not isinstance(result, dict) or 'status' not in result:
        return 502, {'error': (result or {}).get('error') or 'WS 成员无响应'}
    return int(result['status']), result.get('body') or {}


def fetchMemberNodes(member, call, timeout=MEMBER_NODES_TIMEOUT, withStatus=False):
    path = '/api/tasks/nodes?modelStatus=1' if withStatus else '/api/tasks/nodes'
    status, listing = call(member, 'GET', path, timeout=timeout)
    if status != 200:
        return status, {'ok': False, 'error': '成员执行点列表 HTTP %s' % status}
    nodes = listing.get('nodes') if isinstance(listing, dict) else None
    return status, {'nodes': nodes if isinstance(nodes, list) else []}


def localNode(listing):
    return next((n for n in (listing or {}).get('nodes') or []
                 if n.get('kind') == 'local' and n.get('name')), None)


def memberAgentNode(listing, name):
    wanted = str(name or '').strip()
    return next((n for n in (listing or {}).get('nodes') or []
                 if n.get('kind') == 'agent' and n.get('name') == wanted), None)


def memberAgentNodes(listing):
    return [n for n in (listing or {}).get('nodes') or []
            if n.get('kind') == 'agent' and n.get('name')]


def fetchLocalHealth(member, call, timeout=30, listing=None):
    if listing is None:
        status, listing = fetchMemberNodes(member, call, timeout=timeout)
        if status != 200:
            return status, listing
    local = localNode(listing)
    if not local:
        return 502, {'ok': False, 'error': '成员未声明 local 执行点'}
    path = '/api/tasks/nodes/%s/health' % urllib.parse.quote(str(local['name']), safe='')
    status, data = call(member, 'GET', path, timeout=timeout)
    if status != 200:
        return status, {'ok': False, 'error': '成员 local 健康接口 HTTP %s' % status}
    data = dict(data or {})
    data.pop('ok', None)
    data.update(ok=True, kind='federation')
    return 200, data
