# -*- coding: utf-8 -*-
"""P2 一站式运维摘要与分层链路自检（替代主管高频 exec 探测）。

聚合：
1. 节点（本机 + agent_nodes + 联邦成员）
2. 任务台账（activeTotal / running / queued / waiting / paused / resumePending / stale>7d / statusCounts）
3. 磁盘卫生（disk_hygiene.diskUsage，plugins 仅观测不自动删）
4. 分层链路自检（Hub / EasyTier / FRP / WS 联邦 / 执行点），明确区分单路径故障与 Deskport 整体断连
5. 认证与 WS 顶替可观测指标（auth.loginStats + ws_hub 租约统计）
"""
import re
import socket
import time
from urllib.parse import urlparse

import config
from modules import disk_hygiene, meta, task_resume_guard, task_state
from modules import tasks_store as store

STALE_DAYS_DEFAULT = 7.0
_EASYTIER_HOST_RE = re.compile(r'^(10\.\d+\.\d+\.\d+|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+)$')
_FRP_HINT_RE = re.compile(r'frp|tunnel|ngrok|cfargotunnel', re.I)


def _tcp_probe(host, port, timeout=1.5):
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, int((time.monotonic() - t0) * 1000), ''
    except OSError as exc:
        return False, int((time.monotonic() - t0) * 1000), str(exc)[:120]


def _classify_url_layer(url, name='', via=''):
    if via:
        return 'frp'
    parsed = urlparse(str(url or ''))
    host = (parsed.hostname or '').strip()
    if _EASYTIER_HOST_RE.match(host) or 'easytier' in str(name or '').lower():
        return 'easytier'
    if _FRP_HINT_RE.search(host) or _FRP_HINT_RE.search(str(name or '')):
        return 'frp'
    if host in ('127.0.0.1', 'localhost', '::1'):
        return 'hub'
    return 'direct'


def _probe_target(url, probe=False):
    parsed = urlparse(str(url or ''))
    host = parsed.hostname or ''
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    if not host:
        return None, 0, 'no-host'
    if not probe:
        return None, 0, 'not-probed'
    return _tcp_probe(host, port)


def _tasks_summary(now=None):
    now = time.time() if now is None else float(now)
    store.repo.load()
    with store.repo.lock:
        items = list(store.repo.list())
    status_counts = {}
    waiting_reasons = {}
    resume_pending = 0
    stale_count = 0
    stale_sec = STALE_DAYS_DEFAULT * 86400.0
    for t in items:
        st = t.get('status') or 'unknown'
        status_counts[st] = status_counts.get(st, 0) + 1
        if st == 'waiting':
            wr = task_state.deriveWaitingReason(t) or 'idle'
            waiting_reasons[wr] = waiting_reasons.get(wr, 0) + 1
        if t.get('resumePendingConfirm'):
            resume_pending += 1
        if st not in ('closed', 'failed', 'cancelled'):
            ref = float(t.get('lastActiveAt') or t.get('startedAt')
                        or t.get('createdAt') or 0)
            if ref > 0 and (now - ref) >= stale_sec:
                stale_count += 1
    return {
        'activeTotal': len(items),
        'running': status_counts.get('running', 0),
        'queued': status_counts.get('queued', 0),
        'waiting': status_counts.get('waiting', 0),
        'paused': status_counts.get('paused', 0),
        'resumePendingCount': resume_pending,
        'staleCount': stale_count,
        'staleThresholdDays': STALE_DAYS_DEFAULT,
        'statusCounts': status_counts,
        'waitingReasonCounts': waiting_reasons,
    }


def _nodes_summary():
    from modules import agent_nodes
    from modules.federation import core as federation
    from modules.federation.transport import transport_name
    nodes = [{'name': 'local', 'kind': 'local', 'online': True, 'transport': 'local'}]
    for n in (agent_nodes.listNodes() if hasattr(agent_nodes, 'listNodes') else []):
        if isinstance(n, dict) and n.get('name'):
            nodes.append({
                'name': n.get('name'),
                'kind': 'agent-node',
                'online': bool(n.get('online', True)),
                'os': n.get('os') or '',
                'defaultCwd': n.get('defaultCwd') or '',
                'transport': 'tunnel' if n.get('via') else 'http',
            })
    for r in (federation.remotes() or []):
        nodes.append({
            'name': r.get('name') or r.get('id') or '',
            'id': r.get('id') or '',
            'kind': 'federation',
            'transport': transport_name(r),
            'base': r.get('base') or '',
        })
    return nodes


def diagnose_links(probe=False, overrides=None):
    """分层链路自检：Hub / EasyTier / FRP / WS 联邦（含 XMU 成员）。

    overrides（可选，测试或自定义探测输入）：
      {'easytier': {'ok': bool, ...}, 'frp': {...}, 'ws_federation': {...}, 'hub': {...}}
    """
    from modules.federation import core as federation
    from modules.federation import ws_hub
    from modules.federation.transport import is_ws

    ws_list = ws_hub.ws_status() or []
    remotes = federation.remotes() or []
    cfg_probes = config.load().get('linkProbes')
    cfg_probes = cfg_probes if isinstance(cfg_probes, dict) else {}

    layers = {
        'hub': {'ok': True, 'status': 'ok', 'build': meta.BUILD,
                'uptimeSeconds': int(time.time() - meta.STARTED_AT),
                'detail': '本机 Hub 进程在线'},
        'easytier': {'ok': None, 'status': 'unconfigured', 'targets': [], 'detail': '未配置 EasyTier 路径'},
        'frp': {'ok': None, 'status': 'unconfigured', 'targets': [], 'detail': '未配置 FRP/隧道路径'},
        'ws_federation': {'ok': None, 'status': 'unconfigured', 'members': [], 'detail': '无 WS 联邦成员'},
    }

    # 收集 WS 联邦成员（例如 XMU）
    ws_remotes = [r for r in remotes if is_ws(r)]
    if ws_remotes or ws_list:
        by_id = {str(x.get('id') or ''): x for x in ws_list}
        members = []
        any_online = False
        for r in ws_remotes:
            mid = str(r.get('id') or r.get('name') or '')
            st = by_id.get(mid) or {}
            online = bool(st.get('online'))
            any_online = any_online or online
            members.append({
                'id': mid,
                'name': r.get('name') or mid,
                'online': online,
                'leaseId': st.get('leaseId') or '',
                'replaceCount': int(st.get('replaceCount') or 0),
                'lastReplaceReason': st.get('lastReplaceReason') or '',
            })
        for x in ws_list:
            if not any(m['id'] == x.get('id') for m in members):
                online = bool(x.get('online'))
                any_online = any_online or online
                members.append({
                    'id': x.get('id') or '',
                    'name': x.get('name') or x.get('id') or '',
                    'online': online,
                    'leaseId': x.get('leaseId') or '',
                    'replaceCount': int(x.get('replaceCount') or 0),
                    'lastReplaceReason': x.get('lastReplaceReason') or '',
                })
        all_online = bool(members) and all(m['online'] for m in members)
        layers['ws_federation'] = {
            'ok': any_online,
            'status': 'ok' if all_online else ('degraded' if any_online else 'down'),
            'members': members,
            'detail': 'WS 成员在线 %d/%d' % (sum(1 for m in members if m['online']), len(members)),
        }

    # 收集 EasyTier / FRP 目标（来自 linkProbes + remotes + agentNodes）
    targets_by_layer = {'easytier': [], 'frp': []}
    for layer_key in ('easytier', 'frp'):
        raw_t = cfg_probes.get(layer_key)
        if isinstance(raw_t, str) and raw_t.strip():
            targets_by_layer[layer_key].append({'name': layer_key, 'url': raw_t.strip()})
        elif isinstance(raw_t, list):
            for item in raw_t:
                if isinstance(item, str) and item.strip():
                    targets_by_layer[layer_key].append({'name': layer_key, 'url': item.strip()})
                elif isinstance(item, dict) and item.get('url'):
                    targets_by_layer[layer_key].append({'name': str(item.get('name') or layer_key),
                                                        'url': str(item['url'])})
    for r in remotes:
        base = str(r.get('base') or '').strip()
        if not base:
            continue
        lk = _classify_url_layer(base, r.get('name') or '')
        if lk in targets_by_layer:
            targets_by_layer[lk].append({'name': r.get('name') or r.get('id') or lk, 'url': base})
    for n in (config.load().get('agentNodes') or []):
        if not isinstance(n, dict):
            continue
        url = str(n.get('url') or '').strip()
        if not url:
            continue
        lk = _classify_url_layer(url, n.get('name') or '', n.get('via') or '')
        if lk in targets_by_layer:
            targets_by_layer[lk].append({'name': n.get('name') or lk, 'url': url})

    for lk, items in targets_by_layer.items():
        if not items:
            continue
        checked = []
        for it in items:
            ok, ms, err = _probe_target(it['url'], probe=probe)
            checked.append({'name': it['name'], 'url': it['url'],
                            'ok': ok, 'latencyMs': ms, 'error': err})
        if not probe:
            layers[lk] = {'ok': None, 'status': 'configured', 'targets': checked,
                          'detail': '已配置 %d 条路径（传 probe=1 可实测连通性）' % len(checked)}
        else:
            ok_cnt = sum(1 for c in checked if c['ok'] is True)
            layers[lk] = {
                'ok': ok_cnt > 0,
                'status': 'ok' if ok_cnt == len(checked) else ('degraded' if ok_cnt > 0 else 'down'),
                'targets': checked,
                'detail': '%s 可达 %d/%d' % (lk.upper(), ok_cnt, len(checked)),
            }

    if isinstance(overrides, dict):
        for k, v in overrides.items():
            if k in layers and isinstance(v, dict):
                layers[k].update(v)

    return _compose_link_diagnosis(layers)


def _compose_link_diagnosis(layers):
    hub_ok = bool((layers.get('hub') or {}).get('ok', True))

    down_paths = [k for k in ('easytier', 'frp', 'ws_federation')
                  if (layers.get(k) or {}).get('ok') is False]
    up_paths = [k for k in ('easytier', 'frp', 'ws_federation')
                if (layers.get(k) or {}).get('ok') is True]

    deskport_reachable = hub_ok
    if not hub_ok:
        overall = 'down'
        msg = 'Deskport Hub 本机服务异常，整体不可达'
    elif not down_paths:
        overall = 'ok'
        msg = 'Deskport Hub 与已检测链路正常'
    elif up_paths:
        overall = 'degraded'
        msg = ('%s 路径不可达，但 %s 链路正常，Deskport 服务本身未断连（请勿误判为 Deskport 断连）'
               % ('/'.join(p.upper() for p in down_paths),
                  '/'.join(p.upper() for p in up_paths)))
    else:
        overall = 'isolated'
        msg = ('本机 Deskport Hub 正常，但远端传输路径（%s）均不可达；属于网络/隧道层故障，非本机服务崩溃'
               % '/'.join(p.upper() for p in down_paths))

    return {
        'overallStatus': overall,
        'deskportReachable': deskport_reachable,
        'downPaths': down_paths,
        'upPaths': up_paths,
        'message': msg,
        'layers': layers,
    }


def buildSummary(probe=False):
    """构建一站式运维摘要 JSON。"""
    import auth
    from modules.federation import ws_hub
    return {
        'generatedAt': int(time.time()),
        'build': meta.BUILD,
        'nodes': _nodes_summary(),
        'tasks': _tasks_summary(),
        'disk': disk_hygiene.diskUsage(),
        'links': diagnose_links(probe=probe),
        'ws': ws_hub.ws_status() or [],
        'auth': auth.loginStats() if hasattr(auth, 'loginStats') else {},
        'resumeThresholds': {
            'maxIdleHours': task_resume_guard.maxIdleHours(),
            'readonlyHours': task_resume_guard.readonlyHours(),
        },
    }
