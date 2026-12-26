# -*- coding: utf-8 -*-
"""联邦更新看板查询 (Hub 面): 成员 status/nodes 与 WS 成员 info 合成。

从 fed_update_push 拆出 (400 行预算): 推送状态机在 fed_update_push,
这里只做只读查询与看板形状对齐, 不写推送状态。
"""
import time

import requests

import modules.meta as meta
from modules.federation import update_push as fed_update_push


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
    from modules.federation.ws import OFFLINE_AFTER_SEC
    from modules.federation.ws_hub import registry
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
            'targetBuild': row.get('targetBuild') or meta.BUILD,
            # hello 报告不带更新摘要: 标记未知, 别让 delta 误报摘要不同
            'summaryUnknown': True,
            'applied': {'state': report.get('updateState') or '',
                        'message': report.get('message') or ''}}
    state = str(report.get('updateState') or '')
    push = row.get('state') or ''
    target = info['targetBuild']
    # 无推送记录时 hello done 是成员自身上次结果; 有记录才对目标
    atTarget = not row.get('targetBuild') or info['build'] == target
    active = push in ('pending', 'applying')
    # 与落盘 pushState/目标 build 对齐 (Gemini 二次复审#2): failed/
    # offline 不伪装 running; 旧 hello 的 done/failed 只在成员 build
    # 已到目标 (或无进行中推送) 时才算本次结果, 否则仍在更新中
    if push in ('failed', 'offline'):
        status = {'state': push, 'build': info['build'],
                  'message': row.get('lastError') or ''}
    elif not online and not (push == 'done' and (
            atTarget or row.get('currentBuild') == target)):
        # 离线不报旧 hello 终态 (轮询不误判), 等重连对账
        status = {'state': 'running', 'step': '成员离线, 等待重连',
                  'build': info['build']}
    elif state in ('done', 'applied') and atTarget:
        status = {'state': state, 'message': report.get('message') or '',
                  'build': info['build']}
    elif push == 'done' and (atTarget
                             or row.get('currentBuild') == target):
        status = {'state': 'done', 'build': info['build']}
    elif state in ('rolled-back', 'failed', 'dry-run') and not active:
        status = {'state': state, 'message': report.get('message') or '',
                  'build': info['build']}
    elif active or state in ('done', 'applied', 'rolled-back', 'failed'):
        status = {'state': 'running', 'build': info['build'],
                  'step': push or '等待成员到目标版本'}
    else:
        status = {'state': 'pending', 'build': info['build'],
                  'step': '已连接'}
    info['status'] = status
    from modules.federation import report as federation_report
    info['nodes'] = federation_report.report_of(conn)['nodes'] if conn else []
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



def alignPullRow(row, remote):
    """pull 成员看板行与落盘 pushState 对齐 (二次复审#2): 成员 status
    是上一次更新的旧 done 时, 本次推送未到目标 build 前不报 done;
    pushState failed/offline 直接报失败/离线, 不等前端轮询超时。
    原地改 row (build 取 row 已有当前 build)。"""
    push = fed_update_push.get(remote['id']) or {}
    state = push.get('state') or ''
    row['pushState'] = state
    row['targetBuild'] = push.get('targetBuild') or meta.BUILD
    status = row.get('status') if isinstance(row.get('status'), dict) else {}
    if state in ('failed', 'offline'):
        row['status'] = {'state': state, 'build': row.get('build') or '',
                         'message': push.get('lastError') or ''}
    elif push.get('targetBuild') and status.get('state') in \
            ('done', 'applied') and row.get('build') != row['targetBuild']:
        # 旧 done: 本次还没到目标, 报进行中 (pending/applying) 或待更新
        row['status'] = {'state': 'running' if state in
                         ('pending', 'applying') else 'pending',
                         'build': row.get('build') or '',
                         'step': state or '等待成员到目标版本'}
    elif state == 'done' and row.get('build') == row['targetBuild'] \
            and status.get('state') not in ('done', 'applied'):
        row['status'] = {'state': 'done', 'build': row.get('build') or ''}
