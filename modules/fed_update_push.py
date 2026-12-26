# -*- coding: utf-8 -*-
"""联邦更新推送可靠性 (Hub 面): 状态落盘/失败重试/离线补推/健康确认。

原链路失败点 (2026-12-26 梳理): 推送结果只活在 update-all 的 HTTP 响应里,
关掉就没了; 单次失败不重试; WS 离线成员直接 skipped, 上线后没人补推;
成员 accepted 只代表收下包, 应用/回滚结果 Hub 无从得知 (缓应用更甚)。

本模块给每成员记一条落盘状态 (stateDir/fed-update/push-status.json):
目标 build/当前 build/state(pending/applying/done/failed/offline)/
deferred/attempts/lastError/时间。done 只认成员健康回报 (WS hello 的
report.build == 目标, 或 pull 成员 info 轮询), 不认 accepted。
成员侧健康自检与自动回滚在 tools/fed_apply.py (备份/健康探测/回滚旧包),
结果写成员 status.json, 随下次 hello report 回报 Hub 对账。
"""
import io
import json
import logging
import os
import threading
import time

import requests
from flask import Blueprint, jsonify

import config
import modules.meta as meta
from modules import events

_log = logging.getLogger('fed-update-push')
blueprint = Blueprint('fed_update_push', __name__)

STATES = ('pending', 'applying', 'done', 'failed', 'offline')
MAX_ATTEMPTS = 3
# 退避间隔 (秒, 递增); 环境变量可覆盖 (运维/测试), 逗号分隔
RETRY_DELAYS = tuple(
    float(x) for x in os.environ.get(
        'DESKPORT_UPDATE_RETRY_DELAYS', '5,15,45').split(',') if x.strip())
RETRYABLE_CODES = (408, 429, 500, 502, 503, 504)
_lock = threading.Lock()
_repushing = set()          # 正在补推的成员 id, 防 hello 风暴重复补推


def _storePath():
    path = os.path.join(config.stateDir(), 'fed-update')
    os.makedirs(path, exist_ok=True)
    return os.path.join(path, 'push-status.json')


def loadStore():
    try:
        with io.open(_storePath(), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _saveStore(store):
    tmp = _storePath() + '.tmp'
    try:
        with io.open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(store, ensure_ascii=False, indent=1))
        os.replace(tmp, _storePath())
    except OSError as exc:
        _log.warning('push-status 落盘失败: %s', exc)


def record(remote, state, targetBuild='', targetCodeRev='', **fields):
    """合并写一条成员推送状态并落盘; 返回该条目。"""
    mid = str(remote.get('id') or '')
    with _lock:
        store = loadStore()
        row = dict(store.get(mid) or {})
        row.update({'id': mid, 'name': remote.get('name') or row.get('name') or mid,
                    'transport': remote.get('transport') or 'pull',
                    'state': state, 'updatedAt': int(time.time())})
        if targetBuild:
            row['targetBuild'] = targetBuild
        if targetCodeRev:
            row['targetCodeRev'] = targetCodeRev
        row.update(fields)
        store[mid] = row
        _saveStore(store)
        return dict(row)


def get(mid):
    return loadStore().get(str(mid or ''))


def classify(payload, code):
    """推送响应 -> (state, deferred, error, retryable)。
    accepted 只算 applying/pending(deferred), done 等健康回报对账。"""
    payload = payload if isinstance(payload, dict) else {}
    member = payload.get('member') if isinstance(payload.get('member'), dict) \
        else payload
    if payload.get('code') == 'offline' or member.get('error') == '成员离线':
        return 'offline', False, '成员离线', False
    if code < 300 and member.get('accepted') is True:
        if member.get('deferred'):
            return 'pending', True, '', False
        return 'applying', False, '', False
    if code == 409:      # 上一轮进行中/等空闲: 包已在成员侧, 不算失败
        return 'pending', True, str(member.get('error') or '上一轮更新进行中'), False
    error = str(member.get('error') or payload.get('error')
                or 'HTTP %d' % code)
    return 'failed', False, error, code in RETRYABLE_CODES


def pushWithRetry(remote, doPush, targetBuild='', targetCodeRev='',
                  maxAttempts=MAX_ATTEMPTS, delays=None, sleep=time.sleep):
    """doPush() -> (payload, code)。失败退避重试至多 maxAttempts 次;
    离线/永久错误 (403 未开启、400 包问题) 不重试。每次尝试落盘。"""
    delays = RETRY_DELAYS if delays is None else delays
    record(remote, 'pending', targetBuild, targetCodeRev,
           attempts=0, lastError='', deferred=False)
    payload, code, state = {}, 0, 'failed'
    for attempt in range(1, maxAttempts + 1):
        try:
            payload, code = doPush()
        except Exception as exc:            # 推送层异常也算可重试失败
            payload, code = {'error': '推送异常: %s' % exc}, 502
        state, deferred, error, retryable = classify(payload, code)
        record(remote, state, targetBuild, targetCodeRev, attempts=attempt,
               deferred=deferred, lastError=error,
               lastAttemptAt=int(time.time()))
        if state != 'failed' or not retryable or attempt >= maxAttempts:
            break
        delay = delays[min(attempt - 1, len(delays) - 1)] if delays else 0
        events.log('settings.federation.update', remote.get('name') or '',
                   'warn', '推送失败第 %d 次 (%s), %ss 后重试'
                   % (attempt, error, delay), '')
        if delay:
            sleep(delay)
    return payload, code, get(remote.get('id')) or {}


def reconcile(remote, report):
    """成员健康回报对账: report={build, codeRev, updateState, message}。
    目标 build 已生效 -> done; 回滚/失败 -> failed; 否则更新 currentBuild。
    返回对账后的条目 (无记录返回 None)。"""
    row = get(remote.get('id'))
    if not row:
        return None
    report = report if isinstance(report, dict) else {}
    current = str(report.get('build') or '')
    fields = {}
    if current:
        fields['currentBuild'] = current
    if report.get('codeRev'):
        fields['currentCodeRev'] = str(report['codeRev'])
    target = row.get('targetBuild') or ''
    ustate = str(report.get('updateState') or '')
    if target and current == target and ustate not in ('rolled-back', 'failed'):
        return record(remote, 'done', deferred=False, lastError='',
                      healthOk=True, doneAt=int(time.time()), **fields)
    if ustate in ('rolled-back', 'failed') and row.get('state') in (
            'pending', 'applying'):
        return record(remote, 'failed', healthOk=False,
                      lastError=str(report.get('message')
                                    or '成员更新%s' % ustate), **fields)
    if fields:
        return record(remote, row.get('state') or 'pending', **fields)
    return row


def needsRepush(row, report, hubBuild=None):
    """离线/待推/失败且目标仍是 Hub 当前 build、成员还没到目标 -> 补推。"""
    if not row or row.get('state') not in ('offline', 'pending', 'failed'):
        return False
    if row.get('deferred'):
        return False        # 包已在成员侧等空闲, 重推只会 409
    target = row.get('targetBuild') or ''
    if not target or target != (hubBuild or meta.BUILD):
        return False
    return str((report or {}).get('build') or '') != target


def onMemberOnline(remote, report, repush):
    """WS hello 到达: 先对账健康回报, 仍欠目标 build 则后台补推。
    repush(remote) 执行一次完整推送 (含重试)。返回动作名供测试/日志。"""
    row = reconcile(remote, report)
    if not needsRepush(row, report):
        return 'reconciled' if row else 'no-record'
    mid = str(remote.get('id') or '')
    with _lock:
        if mid in _repushing:
            return 'repush-inflight'
        _repushing.add(mid)

    def run():
        try:
            events.log('settings.federation.update', remote.get('name') or '',
                       'ok', '成员上线自动补推 build=%s'
                       % (row.get('targetBuild') or ''), '')
            repush(remote)
        except Exception as exc:            # 补推失败已落盘, 不炸连接线程
            _log.warning('补推 %s 失败: %s', mid, exc)
        finally:
            with _lock:
                _repushing.discard(mid)

    threading.Thread(target=run, daemon=True).start()
    return 'repushing'


def summarize(results, skipped):
    """update-all 汇总分类: 成功(已接受应用中)/缓应用/离线/失败/跳过。"""
    summary = {'total': len(results) + len(skipped), 'applying': 0,
               'deferred': 0, 'offline': 0, 'failed': 0, 'skipped': 0}
    for row in results:
        state = row.get('state') or ('applying' if row.get('ok') else 'failed')
        if state == 'pending':
            summary['deferred'] += 1
        elif state in summary:
            summary[state] += 1
        else:
            summary['failed'] += 1
    for row in skipped:
        if row.get('code') in ('offline', 'unreachable'):
            summary['offline'] += 1
        else:
            summary['skipped'] += 1
    summary['ok'] = summary['failed'] == 0
    return summary


def statusView(remotes, memberInfo=None):
    """agent 可查的推送状态: 落盘记录 + (pull 成员) info 轮询对账。"""
    store = loadStore()
    members = []
    for remote in remotes:
        row = dict(store.get(remote['id']) or {})
        if memberInfo and remote.get('transport') != 'ws' and row:
            info, why = memberInfo(remote)
            if not why and info:
                row = reconcile(remote, {
                    'build': info.get('build'), 'codeRev': info.get('codeRev'),
                    'updateState': (info.get('pending') or {}).get('state')}) \
                    or row
        members.append({
            'id': remote['id'], 'name': remote.get('name') or '',
            'transport': remote.get('transport') or 'pull',
            'state': row.get('state') or 'unknown',
            'targetBuild': row.get('targetBuild') or '',
            'currentBuild': row.get('currentBuild') or '',
            'deferred': bool(row.get('deferred')),
            'attempts': row.get('attempts') or 0,
            'lastError': row.get('lastError') or '',
            'healthOk': row.get('healthOk'),
            'updatedAt': row.get('updatedAt') or 0})
    return {'hubBuild': meta.BUILD, 'hubCodeRev': meta.CODEREV,
            'members': members,
            'summary': summarize(
                [{'state': m['state'], 'ok': m['state'] in ('done', 'applying')}
                 for m in members if m['state'] != 'unknown'],
                [{'code': 'offline'} for m in members
                 if m['state'] == 'unknown'])}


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
    row = get(remote['id']) or {}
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


@blueprint.route('/api/agent/federation/update-status', methods=['GET'])
def agentUpdateStatus():
    """全权主管查推送状态 (目标/当前 build、状态、失败原因、时间)。"""
    from modules.agent_api import requireAgentScope
    from modules import fed_update, federation
    agent, err = requireAgentScope()
    if agent is None:
        return err
    return jsonify(statusView(federation.remotes(),
                              memberInfo=fed_update._memberInfo))


def pushAll(remotes, build, codeRev, pushWs, pushPull, memberInfo):
    """update-all 编排: WS/pull 分流、重试、落盘、分类汇总。
    pushWs(remote)/pushPull(remote) -> (payload, code)。"""
    results, skipped = [], []
    for remote in remotes:
        if remote.get('transport') == 'ws':
            payload, code, row = pushWithRetry(
                remote, lambda r=remote: pushWs(r), build, codeRev)
            if row.get('state') == 'offline':
                skipped.append({'id': remote['id'], 'name': remote['name'],
                                'reason': 'WS 成员离线（上线自动补推）',
                                'code': 'offline', 'state': 'offline'})
            else:
                results.append(_resultRow(remote, row, payload, via='ws'))
            continue
        info, why = memberInfo(remote)
        if why:
            record(remote, 'offline', build, codeRev, lastError=why,
                   attempts=0)
            skipped.append({'id': remote['id'], 'name': remote['name'],
                            'reason': why, 'code': 'unreachable',
                            'state': 'offline'})
            continue
        if info.get('enabled') is not True:
            record(remote, 'failed', build, codeRev, attempts=0,
                   lastError='成员未开启联邦更新',
                   currentBuild=info.get('build') or '')
            skipped.append({'id': remote['id'], 'name': remote['name'],
                            'reason': '成员未开启联邦更新', 'code': 'disabled',
                            'state': 'failed'})
            continue
        payload, code, row = pushWithRetry(
            remote, lambda r=remote: pushPull(r), build, codeRev)
        row = record(remote, row.get('state') or 'failed',
                     currentBuild=info.get('build') or '')
        results.append(_resultRow(remote, row, payload.get('member')))
    return results, skipped, summarize(results, skipped)


def _resultRow(remote, row, member, via=''):
    out = {'id': remote['id'], 'name': remote['name'],
           'ok': row.get('state') in ('applying', 'done') or (
               row.get('state') == 'pending' and row.get('deferred')
               and not row.get('lastError')),
           'state': row.get('state'), 'deferred': bool(row.get('deferred')),
           'attempts': row.get('attempts'),
           'error': row.get('lastError') or None, 'member': member}
    if via:
        out['via'] = via
    return out
