# -*- coding: utf-8 -*-
"""联邦更新看板查询 (Hub 面): 成员 status/nodes 与 WS 成员 info 合成。

从 fed_update_push 拆出 (400 行预算): 推送状态机在 fed_update_push,
这里只做只读查询与看板形状对齐, 不写推送状态。
"""
import time

import requests

import modules.meta as meta
from modules import fed_update_push


def memberStatus(remote):
    try:
        r = requests.get(remote['base'] + '/api/federation/update/status',
                         headers={'X-Deskport-Token': remote['token']}, timeout=4)
        return r.json() if r.status_code == 200 else {}, 'HTTP %d' % r.status_code
    except (requests.RequestException, ValueError) as exc:
        return {}, '成员不可达: %s' % exc

def nodeView(item):
    status = item.get('modelStatus') or {}
    status = status if isinstance(status, dict) else {}
    good = sum(1 for v in status.values() if isinstance(v, dict) and v.get('usable') is True)
    bad = sum(1 for v in status.values() if isinstance(v, dict) and v.get('usable') is False)
    unknown = max(0, len(status) - good - bad)
    health = ('%d 可用 / %d 不可用 / %d 未确认' % (good, bad, unknown)
              if status else '未探测')
    return {'name': str(item.get('name') or ''), 'kind': str(item.get('kind') or ''),
            'via': str(item.get('via') or ''), 'os': str(item.get('os') or ''),
            'health': health, 'usable': good, 'unavailable': bad}

def memberNodes(remote):
    try:
        r = requests.get(remote['base'] + '/api/tasks/nodes?modelStatus=1',
                         headers={'X-Deskport-Token': remote['token']}, timeout=4)
        if r.status_code != 200:
            return [], '成员执行点 HTTP %d' % r.status_code
        data = r.json()
        if not isinstance(data, dict) or not isinstance(data.get('nodes'), list):
            return [], '成员执行点响应格式错误'
        return [nodeView(n) for n in data['nodes'] if isinstance(n, dict)], ''
    except (requests.RequestException, ValueError) as exc:
        return [], '成员执行点不可达: %s' % exc

def wsMemberInfo(remote):
    """WS 成员的更新看板 info (hubStatus 用): 无 HTTP 上游可问, 从
    registry 连接的 hello 健康报告 + 推送落盘状态合成, 形状与 pull
    成员 _memberInfo 对齐。返回 (info, why); 离线 why 非空但 info 带
    上次已知 build, 看板不至于一片空白。"""
    from modules.federation_ws import OFFLINE_AFTER_SEC, registry
    conn = registry().connections.get(remote['id'])
    row = fed_update_push.get(remote['id']) or {}
    online = bool(conn) and not getattr(conn, 'closed', False) \
        and time.time() - conn.last_seen <= OFFLINE_AFTER_SEC
    report = (conn.report.get('hello') or {}) if conn else {}
    caps = ((conn.scope or {}).get('capabilities') or {}) if conn else {}
    info = {'build': report.get('build') or row.get('currentBuild') or '',
            'commit': report.get('commit') or '',
            'codeRev': report.get('codeRev')
            or row.get('currentCodeRev') or '',
            'dirty': report.get('dirty') is True,
            'enabled': bool(caps.get('update')) if online else False,
            'transport': 'ws', 'online': online,
            'lastSeen': int(conn.last_seen) if conn else 0,
            'pushState': row.get('state') or '',
            # hello 报告不带更新摘要: 标记未知, 别让 delta 误报摘要不同
            'summaryUnknown': True,
            'applied': {'state': report.get('updateState') or '',
                        'message': report.get('message') or ''}}
    state = str(report.get('updateState') or '')
    if not online:
        status = {'state': 'running', 'step': '成员离线, 等待重连',
                  'build': info['build']}
    elif state in ('done', 'applied', 'rolled-back', 'failed', 'dry-run'):
        status = {'state': state, 'message': report.get('message') or '',
                  'build': info['build']}
    elif row.get('state') == 'done':
        status = {'state': 'done', 'build': info['build']}
    else:
        status = {'state': 'running', 'build': info['build'],
                  'step': row.get('state') or '已连接'}
    info['status'] = status
    nodes = (conn.report.get('nodes.report') if conn else None)
    if isinstance(nodes, dict):
        nodes = nodes.get('nodes')
    info['nodes'] = nodes if isinstance(nodes, list) else []
    return info, ('' if online else 'WS 成员离线（上线自动补推）')


def memberDelta(info, hubUpdate, hubVersion):
    applied = info.get('applied') if isinstance(info.get('applied'), dict) else {}
    hubBuild = str(hubUpdate.get('build') or hubVersion.get('build') or '')
    memberBuild = str(info.get('build') or '')
    appliedBuild = str(applied.get('summaryBuild') or applied.get('build') or '')
    buildMatch = bool(hubBuild and memberBuild and hubBuild == memberBuild)
    hubCode, memberCode = meta.codeRevOf(hubVersion), meta.codeRevOf(info)
    if hubCode and memberCode:
        compareBy = 'codeRev'
        codeRevMatch = hubCode == memberCode
        versionMatch = codeRevMatch
    else:
        compareBy = 'build' if hubBuild and memberBuild else ''
        codeRevMatch = None
        versionMatch = buildMatch if compareBy else False
    summaryMatch = info.get('summaryUnknown') is True or (
        applied.get('title') == hubUpdate.get('title')
        and applied.get('urgency') == hubUpdate.get('urgency'))
    return {'hubBuild': hubBuild, 'memberBuild': memberBuild,
            'buildMatch': buildMatch, 'hubCodeRev': hubCode, 'memberCodeRev': memberCode,
            'codeRevMatch': codeRevMatch, 'compareBy': compareBy,
            'versionMatch': versionMatch, 'hubTitle': hubUpdate.get('title') or '',
            'hubUrgency': hubUpdate.get('urgency') or '',
            'appliedBuild': appliedBuild, 'appliedTitle': applied.get('title') or '',
            'appliedUrgency': applied.get('urgency') or '', 'summaryMatch': summaryMatch,
            'needsUpdate': bool(compareBy) and (not versionMatch or not summaryMatch)}

