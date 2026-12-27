# -*- coding: utf-8 -*-
"""WS 成员观测上报: 成员自述 summary + 执行点 nodes 的采集/清洗/缓存消费。

成员在 hello.report 里带首份, 之后周期帧 nodes.report 刷新 (见
federation_client); Hub 侧清洗后缓存进 conn.report, 机群页与
/api/tasks/nodes 消费缓存, 不再对 WS 成员走 HTTP。旧成员不发
summary/nodes 时清洗结果为空, 消费方回落 WS 通道 task.call。
签名材料不变: summary/nodes 在既有 report 字段内, report 已纳入
hello 签名 (federation_ws.hello_signed_bytes), 旧 Hub 忽略未知键。
"""
import time

import config

MAX_NODES = 64
STALE_SEC = 180        # 周期上报 60s 一份; 超过 3 份没来视为陈旧走通道
_OFFLINE_AFTER_SEC = 60


def _s(value, cap=120):
    return str(value or '')[:cap]


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _strs(value, cap=50, width=200):
    if not isinstance(value, list):
        return []
    return [_s(v, width) for v in value[:cap] if str(v or '').strip()]


def clean_summary(raw):
    """成员 summary 白名单清洗 (与 fleet.summary 形状对齐): 只留机群页
    展示字段, 路径/令牌类未知键一律丢弃, 列表与字符串封顶防灌爆。"""
    raw = raw if isinstance(raw, dict) else {}
    disk = raw.get('disk') if isinstance(raw.get('disk'), dict) else {}
    services = []
    for svc in (raw.get('services') or [])[:20]:
        if isinstance(svc, dict) and svc.get('kind'):
            services.append({'kind': _s(svc.get('kind'), 40),
                             'configured': svc.get('configured') is True,
                             'ok': svc.get('ok') is True,
                             'pid': _int(svc.get('pid')),
                             'sessions': _int(svc.get('sessions'))})
    peers = []
    for peer in (raw.get('visiblePeers') or [])[:32]:
        if isinstance(peer, dict) and peer.get('id'):
            peers.append({'id': _s(peer.get('id'), 40),
                          'name': _s(peer.get('name'), 40),
                          'base': _s(peer.get('base'), 200)})
    out = {'build': _s(raw.get('build'), 80), 'host': _s(raw.get('host'), 80),
           'startedAt': _int(raw.get('startedAt')),
           'uptimeSeconds': _int(raw.get('uptimeSeconds')),
           'runningTasks': _int(raw.get('runningTasks')),
           'configStamp': _s(raw.get('configStamp'), 40),
           'disk': {'freeBytes': _int(disk.get('freeBytes')),
                    'totalBytes': _int(disk.get('totalBytes'))}
           if disk else {},
           'services': services, 'visiblePeers': peers}
    return out if (out['build'] or services or out['disk']) else {}


def _clean_model_status(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for model, status in list(raw.items())[:50]:
        if isinstance(status, dict):
            out[_s(model, 80)] = {
                'usable': status.get('usable')
                if isinstance(status.get('usable'), bool) else None,
                'checkedAt': _int(status.get('checkedAt')),
                'error': _s(status.get('error'), 200)}
    return out


def clean_node(raw):
    """单个执行点清洗: 只认成员本机 local/agent, 不许伪造 federation
    条目冒充别的成员; 字段与 /api/tasks/nodes 条目同名。"""
    if not isinstance(raw, dict):
        return None
    name, kind = _s(raw.get('name'), 80).strip(), raw.get('kind')
    if not name or kind not in ('local', 'agent'):
        return None
    efforts = {}
    if isinstance(raw.get('modelEfforts'), dict):
        for model, levels in list(raw['modelEfforts'].items())[:50]:
            efforts[_s(model, 80)] = _strs(levels, cap=10, width=40)
    node = {'name': name, 'kind': kind, 'via': _s(raw.get('via'), 80),
            'models': _strs(raw.get('models'), width=80),
            'defaultModel': _s(raw.get('defaultModel'), 80),
            'modelSelectable': raw.get('modelSelectable') is True,
            'modelEfforts': efforts,
            'os': _s(raw.get('os'), 20), 'shells': _strs(raw.get('shells'),
                                                         cap=10, width=40),
            'cwdRoots': _strs(raw.get('cwdRoots'), cap=20),
            'online': raw.get('online') is True,
            'lastSeen': _int(raw.get('lastSeen')) or None,
            'modelStatus': _clean_model_status(raw.get('modelStatus')),
            'usableModels': _strs(raw.get('usableModels'), width=80)}
    if raw.get('defaultCwd'):
        node['defaultCwd'] = _s(raw.get('defaultCwd'), 200)
    return node


def clean_nodes(raw):
    out, seen = [], set()
    for item in (raw or [])[:MAX_NODES] if isinstance(raw, list) else []:
        node = clean_node(item)
        if node and (node['kind'], node['name']) not in seen:
            seen.add((node['kind'], node['name']))
            out.append(node)
    return out


def clean_report(raw):
    raw = raw if isinstance(raw, dict) else {}
    return {'summary': clean_summary(raw.get('summary')),
            'nodes': clean_nodes(raw.get('nodes')),
            'reportedAt': _int(raw.get('reportedAt'))}


def collect_nodes():
    """成员侧采集本机 local + agent 执行点 (不含本机 remotes, 防递归
    拉取/成环; Hub 侧自己拼 federation 条目)。形状对齐 nodesList。"""
    from modules import agent_nodes, node_path
    from modules.model_availability import nodeModelStatus

    def entry(name, via, kind):
        models, default = agent_nodes.nodeModelsFor(name)
        plat = node_path.nodePlatform(name)
        last_seen, online = agent_nodes.nodeHealth(name)
        item = {'name': name, 'via': via, 'kind': kind, 'models': models,
                'defaultModel': default, 'online': bool(online),
                'lastSeen': last_seen,
                'modelSelectable': bool(models or default),
                'modelEfforts': agent_nodes.nodeModelEffortsMap(name),
                'os': plat['os'], 'shells': plat['shells'],
                'cwdRoots': plat['cwdRoots']}
        if plat['defaultCwd']:
            item['defaultCwd'] = plat['defaultCwd']
        try:
            item.update(nodeModelStatus(name))
        except Exception:
            pass
        return item

    nodes = []
    for node in config.getAgentNodes():
        try:
            nodes.append(entry(node['name'], node.get('via') or '', 'agent'))
        except Exception:
            continue
    local = config.getLocalAgentNode()
    try:
        nodes.append(entry(local['name'] if local else 'local', '', 'local'))
    except Exception:
        nodes.append({'name': 'local', 'kind': 'local', 'models': [],
                      'defaultModel': ''})
    return nodes


def collect_report(scope=None):
    """成员侧一份观测上报。tasks 能力关掉时不报执行点 (scope 封顶);
    summary 采集失败不拦握手/心跳, 回空摘要。"""
    summary = {}
    try:
        from modules import fleet
        summary = fleet.summary()
    except Exception:
        summary = {}
    caps = ((scope or {}).get('capabilities') or {})
    nodes = []
    if caps.get('tasks') != 'none':
        try:
            nodes = collect_nodes()
        except Exception:
            nodes = []
    return {'summary': summary, 'nodes': nodes,
            'reportedAt': int(time.time())}


def report_of(conn):
    """Hub 侧取连接最新观测: 周期帧 nodes.report 优先于 hello 首份
    (按 reportedAt 比新旧, 无时间戳的周期帧视为更新)。"""
    report = getattr(conn, 'report', None) or {}
    hello = clean_report(report.get('hello'))
    periodic = clean_report(report.get('nodes.report'))
    if periodic['summary'] or periodic['nodes']:
        if periodic['reportedAt'] >= hello['reportedAt']:
            return {'summary': periodic['summary'] or hello['summary'],
                    'nodes': periodic['nodes'] or hello['nodes'],
                    'reportedAt': periodic['reportedAt']
                    or hello['reportedAt']}
    return hello


def cached_nodes(member_id, now=None):
    """WS 成员缓存的执行点列表; 未连接/离线/上报陈旧/旧成员未上报
    返回 None, 调用方回落 WS 通道 task.call 现查。"""
    from modules.federation.ws_hub import registry
    conn = registry().connections.get(member_id)
    if conn is None or getattr(conn, 'closed', False):
        return None
    now = time.time() if now is None else now
    if now - conn.last_seen > _OFFLINE_AFTER_SEC:
        return None
    report = report_of(conn)
    if not report['nodes']:
        return None
    if report['reportedAt'] and now - report['reportedAt'] > STALE_SEC:
        return None
    return report['nodes']


def ws_status_rows(connections, now=None):
    """ws_status 形状 + 观测缓存 (summary/nodes/reportedAt), 机群页消费。"""
    now = time.time() if now is None else now
    rows = []
    for conn in list(connections):
        report = report_of(conn)
        lm = getattr(conn, 'lease_meta', None) or {}
        rows.append({'id': conn.member_id, 'name': conn.name,
                     'online': now - conn.last_seen <= _OFFLINE_AFTER_SEC,
                     'lastSeen': int(conn.last_seen), 'scope': conn.scope,
                     'summary': report['summary'], 'nodes': report['nodes'],
                     'reportedAt': report['reportedAt'],
                     'leaseId': getattr(conn, 'lease_id', '') or lm.get('leaseId', ''),
                     'replaceCount': int(lm.get('replaceCount') or 0),
                     'lastReplaceReason': lm.get('lastReplaceReason') or '',
                     'lastReplacedAt': int(lm.get('lastReplacedAt') or 0)})
    return rows
