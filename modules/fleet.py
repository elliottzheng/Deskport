# -*- coding: utf-8 -*-
"""机群观测 — hub 单向拉取成员摘要；成员永远不需要知道 hub 的地址。

设计取舍（2026-11-17，主人拍板）：操作全在 hub，成员只是执行面，所以
- 配置只有一处：hub 的 remotes[]（base + token），成员侧不加任何新配置项；
- 状态由 hub 主动拉（GET /api/federation/summary），不是成员推；成员下线
  不需要它自己知道，hub 探测超时即可判定；
- 指令队列、配置下发都复用这条 hub→成员通道（本模块只管观测）。

页面：GET /api/fleet 一次拿全（含 lastSeen 与连续失败次数），前端只渲染。
没有常驻轮询线程：页面开着才拉，且按 POLL_SECONDS 节流；没人看就不打网络。
连续 ALERT_AFTER 次拉不到记一条 fleet.alert 审计，页面标红。
"""
import io
import json
import logging
import os
import shutil
import socket
import time

import requests
from flask import Blueprint, jsonify

import config
import modules.meta as meta
from modules import events, internal_api, tasks_store
from modules.federation import core as federation

_log = logging.getLogger('fleet')
blueprint = Blueprint('fleet', __name__)

POLL_SECONDS = 60
ALERT_AFTER = 3
PROBE_TIMEOUT = 4
MAX_MACHINES = 32

def _statePath():
    return os.path.join(config.stateDir(), 'fleet.json')


def loadState():
    try:
        with io.open(_statePath(), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _saveState(state):
    try:
        path = _statePath()
        tmp = path + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(state, ensure_ascii=False, indent=1))
        os.replace(tmp, path)
    except OSError:
        pass


def summary():
    """成员自述：构建号、服务、磁盘、在跑任务数、可见邻居。只读，不带
    任何文件路径；visiblePeers 是拓扑信息（id/名字/base），不含令牌——
    hub 据此决定跨机传输走成员直连还是 hub 中转（批次 RELAY-DIRECT）。"""
    try:
        services = internal_api.services(timeout=1.0)
    except Exception:                       # 守护进程不在也不能让摘要整体挂
        services = []
    peers = []
    try:
        for r in (federation.remotes() or [])[:MAX_MACHINES]:
            pid = str(r.get('id') or r.get('name') or '').strip()
            if pid:
                peers.append({'id': pid, 'name': str(r.get('name') or pid),
                              'base': str(r.get('base') or '').rstrip('/')})
    except Exception:
        peers = []
    disk = {}
    try:
        usage = shutil.disk_usage(meta.BASE_DIR)
        disk = {'freeBytes': usage.free, 'totalBytes': usage.total}
    except OSError:
        pass
    try:
        running = tasks_store.repo.runningCount()
    except Exception:
        running = 0
    try:
        st = os.stat(config.CONFIG_PATH)
        configStamp = '%d-%d' % (int(st.st_mtime), st.st_size)
    except OSError:
        configStamp = ''
    return {
        'build': meta.BUILD,
        'startedAt': int(meta.STARTED_AT),
        'uptimeSeconds': int(time.time() - meta.STARTED_AT),
        'host': socket.gethostname(),
        'services': [{k: s.get(k) for k in ('kind', 'configured', 'ok', 'pid', 'sessions')}
                     for s in services],
        'disk': disk,
        'runningTasks': running,
        'configStamp': configStamp,
        'visiblePeers': peers,
    }


def _probe(remote):
    """拉一台成员；返回 (ok, summary, error)。"""
    started = time.monotonic()
    try:
        resp = requests.get(remote['base'] + '/api/federation/summary',
                            headers={'X-Deskport-Token': remote.get('token') or ''},
                            timeout=PROBE_TIMEOUT)
    except requests.RequestException as exc:
        return False, {}, str(exc)[:200], 0
    cost = int((time.monotonic() - started) * 1000)
    if resp.status_code != 200:
        return False, {}, 'HTTP %d' % resp.status_code, cost
    try:
        data = resp.json()
    except ValueError:
        return False, {}, '返回不是 JSON', cost
    if not isinstance(data, dict):
        return False, {}, '返回结构不对', cost
    return True, data, '', cost


def _wsStatus():
    from modules.federation.ws_hub import ws_status
    return {str(x.get('id') or ''): x for x in (ws_status() or [])}


def _transport(remote):
    from modules.federation.transport import transport_name
    return transport_name(remote)


def _isWs(remote):
    from modules.federation.transport import is_ws
    return is_ws(remote)


def _machineRow(remote, entry, now):
    row = {'id': remote['id'], 'name': remote.get('name') or remote['id'],
           'base': remote.get('base') or '', 'token': bool(remote.get('token')),
           'files': remote.get('files') is True,
           'transport': _transport(remote)}
    entry = entry or {}
    lastSeen = entry.get('lastSeen') or 0
    row.update({
        'ok': bool(entry.get('ok')),
        'lastSeen': lastSeen,
        'ageSeconds': int(now - lastSeen) if lastSeen else None,
        'fails': int(entry.get('fails') or 0),
        'alert': int(entry.get('fails') or 0) >= ALERT_AFTER,
        'summary': entry.get('summary') or {},
        'error': entry.get('error') or '',
        'latencyMs': entry.get('latencyMs') or 0,
        'scope': entry.get('scope') or {},
    })
    return row


def poll(force=False):
    """探测全部成员并落状态；force=False 时按 POLL_SECONDS 节流。"""
    now = time.time()
    state = loadState()
    machines = state.get('machines') or {}
    if not force and (now - float(state.get('polledAt') or 0)) < POLL_SECONDS:
        return state
    seenIds = set()
    wsMap = None
    for remote in (federation.remotes() or [])[:MAX_MACHINES]:
        mid = str(remote.get('id') or '')
        if not mid:
            continue
        seenIds.add(mid)
        entry = dict(machines.get(mid) or {})
        if _isWs(remote):   # WS 成员无 HTTP base, 看连接状态
            if wsMap is None:
                try:
                    wsMap = _wsStatus()
                except Exception:
                    wsMap = {}
            st = wsMap.get(mid) or {}
            if st.get('online'):
                # summary 消费 WS 上报缓存 (hello/nodes.report); 旧成员
                # 未上报则保留上次已知, 不再硬编码 {}
                summary = st.get('summary') or entry.get('summary') or {}
                entry.update(ok=True, fails=0, error='', latencyMs=0,
                             summary=summary,
                             build=summary.get('build') or '',
                             lastSeen=st.get('lastSeen') or now,
                             scope=st.get('scope') or {})
            else:
                fails = int(entry.get('fails') or 0) + 1
                entry.update(ok=False, fails=fails, latencyMs=0,
                             scope=st.get('scope') or entry.get('scope') or {},
                             error='WS 未连接' if not st else 'WS 离线')
                if st.get('lastSeen'):
                    entry['lastSeen'] = st['lastSeen']
                if fails == ALERT_AFTER:
                    events.log('fleet.alert', remote.get('name') or mid,
                               'fail', 'WS 连续 %d 次离线' % fails)
            machines[mid] = entry
            continue
        ok, data, error, cost = _probe(remote)
        entry['latencyMs'] = cost
        if ok:
            entry.update(ok=True, lastSeen=now, fails=0, error='',
                         summary=data, build=data.get('build') or '')
        else:
            fails = int(entry.get('fails') or 0) + 1
            wasAlert = fails - 1 >= ALERT_AFTER
            entry.update(ok=False, fails=fails, error=error)
            if fails == ALERT_AFTER and not wasAlert:
                events.log('fleet.alert', remote.get('name') or mid, 'fail',
                           '连续 %d 次拉不到: %s' % (fails, error))
        machines[mid] = entry
    for gone in set(machines) - seenIds:      # 远端被删了就别再展示
        machines.pop(gone, None)
    state.update(machines=machines, polledAt=now)
    _saveState(state)
    return state


def machines():
    """给页面用的一行一台（状态与配置合并）。第一行是 hub 自己——
    控制面自身的服务状态同样要被看见，不能只列成员。"""
    state = poll(force=False)
    entries = state.get('machines') or {}
    now = time.time()
    rows = [{
        'id': '', 'name': config.getBrandName() or 'hub', 'base': 'local',
        'transport': 'local', 'files': True,
        'ok': True, 'self': True, 'build': meta.BUILD,
        'summary': summary(), 'error': '', 'latencyMs': 0,
        'ageSeconds': 0, 'fails': 0, 'alert': False,
    }]
    remotes = [r for r in (federation.remotes() or [])[:MAX_MACHINES]
               if str(r.get('id') or '')]
    # pull legacy 只合并进同名且唯一的 WS 行; 同名两台 WS 按 id 各自
    # 成行不误合并, pull 归属不明时也独立成行 (不吞任何一台)
    wsCount = {}
    for r in remotes:
        if _isWs(r):
            key = str(r.get('name') or r['id']).strip().lower()
            wsCount[key] = wsCount.get(key, 0) + 1
    mergeNames = {name for name, count in wsCount.items() if count == 1}
    merged = {}
    for remote in remotes:
        name = str(remote.get('name') or remote['id']).strip().lower()
        if name in mergeNames and not _isWs(remote):
            legacy = {'id': remote['id'], 'transport': _transport(remote),
                      'base': remote.get('base') or '',
                      'ok': bool((entries.get(remote['id']) or {}).get('ok'))}
            merged.setdefault(name, []).append(legacy)
            continue
        row = _machineRow(remote, entries.get(remote['id']), now)
        rows.append(row)
        if name in mergeNames:
            merged.setdefault(name, [])
            row['_mergeName'] = name
    for row in rows:
        name = row.pop('_mergeName', None)
        if name is not None:
            row['legacy'] = merged.get(name) or []
    return {'hubBuild': meta.BUILD, 'polledAt': state.get('polledAt') or 0,
            'pollSeconds': POLL_SECONDS, 'alertAfter': ALERT_AFTER,
            'machines': rows}


@blueprint.route('/api/federation/summary', methods=['GET'])
def memberSummary():
    """成员面：hub 来拉状态时回这个（只读，token 鉴权在 authGuard）。"""
    return jsonify(summary())


@blueprint.route('/api/fleet', methods=['GET'])
def fleetView():
    return jsonify(machines())


@blueprint.route('/api/fleet/refresh', methods=['POST'])
def fleetRefresh():
    poll(force=True)
    return jsonify(machines())


def register(app):
    app.register_blueprint(blueprint)
