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
from flask import Blueprint, jsonify
import config
import modules.meta as meta
from modules import events
from modules.federation import transport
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
def record(remote, state, targetBuild='', targetCodeRev='',
           keepDone=False, claim=False, expectSeq=None, expectTarget=None,
           skipActiveSameTarget=False, **fields):
    """合并写一条成员推送状态并落盘; 返回该条目。
    Dot 预验收 WS-2 跨目标竞态: claim=True 是新一轮推送认领目标
    (目标变化时 targetSeq+1); 后续记录带 expectSeq, 代次已被更新
    目标认领时迟到记录整条丢弃。expectTarget 是对账类记录的原子
    校验 (读到的目标已被换掉就不写)。"""
    mid = str(remote.get('id') or '')
    with _lock:
        store = loadStore(); row = dict(store.get(mid) or {})
        if expectSeq is not None \
                and int(row.get('targetSeq') or 0) != expectSeq:
            return dict(row)          # 旧代次迟到记录, 不覆盖新目标
        if expectTarget is not None \
                and (row.get('targetBuild') or '') != expectTarget:
            return dict(row)
        if skipActiveSameTarget and targetBuild \
                and row.get('state') in ('applying', 'done') \
                and row.get('targetBuild') == targetBuild:
            return dict(row)
        # Dot WS-2: 健康回报已确认 done 后, 同目标迟到 accepted 不得降级
        if keepDone and row.get('state') == 'done' and state != 'done' \
                and (not targetBuild or targetBuild == row.get('targetBuild')):
            return dict(row)
        if targetBuild and row.get('targetBuild') \
                and targetBuild != row['targetBuild']:
            row['healthOk'] = False; row['doneAt'] = 0   # Dot P2-6 目标绑定
            if claim:
                row['targetSeq'] = int(row.get('targetSeq') or 0) + 1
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
def get(mid): return loadStore().get(str(mid or ''))
def recordPending(remotes, build, codeRev):
    """后台任务真启动后才写 pending (Gemini 二次复审#1): 请求线程在
    startJob 前写会覆写 alreadyRunning 任务的 done/applying/failed。
    另一任务正推同目标 (applying) 时不打回 pending。"""
    for remote in remotes:
        # 认领+跳过同目标进行中/已完成须同锁原子判定, 防并发 done 被覆盖
        record(remote, 'pending', build, codeRev, claim=True,
               skipActiveSameTarget=True, attempts=0,
               lastError='', deferred=False)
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
    if code == 409 and (payload.get('hubBusy')
                        or payload.get('status') == 'pushing'):
        # Dot WS-3: Hub 本地忙, 包根本没发出, 不是成员 deferred;
        # 可重试, 耗尽后 pending/deferred=False 上线仍补推
        return 'pending', False, str(payload.get('error') or 'Hub 推送忙'), True
    if code == 409:      # 成员上一轮进行中/等空闲: 包已在成员侧
        return 'pending', True, str(member.get('error') or '上一轮更新进行中'), False
    error = str(member.get('error') or payload.get('error')
                or 'HTTP %d' % code)
    return 'failed', False, error, code in RETRYABLE_CODES
def pushWithRetry(remote, doPush, targetBuild='', targetCodeRev='',
                  maxAttempts=MAX_ATTEMPTS, delays=None, sleep=time.sleep):
    """doPush() -> (payload, code)。失败退避重试至多 maxAttempts 次;
    离线/永久错误 (403 未开启、400 包问题) 不重试。每次尝试落盘。"""
    delays = RETRY_DELAYS if delays is None else delays
    claimed = record(remote, 'pending', targetBuild, targetCodeRev,
                     keepDone=True, claim=True,
                     attempts=0, lastError='', deferred=False)
    seq = int(claimed.get('targetSeq') or 0)
    payload, code, state, attempt = {}, 0, 'failed', 0
    # Dot 复验 P1: backoff 期间新目标认领后, 旧代次不得再 doPush
    while int((get(remote.get('id')) or {}).get('targetSeq') or 0) == seq:
        attempt += 1
        try:
            payload, code = doPush()
        except Exception as exc:            # 推送层异常也算可重试失败
            payload, code = {'error': '推送异常: %s' % exc}, 502
        state, deferred, error, retryable = classify(payload, code)
        row = record(remote, state, targetBuild, targetCodeRev,
                     keepDone=True, expectSeq=seq, attempts=attempt,
                     deferred=deferred, lastError=error,
                     lastAttemptAt=int(time.time()))
        if int(row.get('targetSeq') or 0) != seq:
            break       # 已被更新目标认领, 旧目标不再重试推送
        hub_busy = state == 'pending' and retryable and not deferred
        limit = max(maxAttempts, 12) if hub_busy else maxAttempts
        if not retryable or attempt >= limit:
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
    # expectTarget: 目标已被新一轮认领时旧回报整条丢弃
    applied = ustate == 'done' and str(report.get('updateBuild') or '') == target
    if target and (current == target or applied) \
            and ustate not in ('rolled-back', 'failed'):
        return record(remote, 'done', target, expectTarget=target,
                      deferred=False, lastError='',
                      healthOk=True, doneAt=int(time.time()), **fields)
    if ustate in ('rolled-back', 'failed') and row.get('state') in (
            'pending', 'applying'):
        return record(remote, 'failed', expectTarget=target, healthOk=False,
                      lastError=str(report.get('message')
                                    or '成员更新%s' % ustate), **fields)
    if fields:
        return record(remote, row.get('state') or 'pending',
                      expectTarget=target, **fields)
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
    summary = {'total': len(results) + len(skipped), 'done': 0,
               'applying': 0, 'pending': 0, 'deferred': 0, 'offline': 0,
               'failed': 0, 'skipped': 0, 'unknown': 0}
    for row in results:
        state = row.get('state') or ('applying' if row.get('ok') else 'failed')
        if state == 'pending':   # pending 独立计数, 不冒充缓应用
            summary['deferred' if row.get('deferred') else 'pending'] += 1
        elif state in summary:
            summary[state] += 1
        else:
            summary['failed'] += 1
    for row in skipped:
        if row.get('code') in ('offline', 'unreachable'):
            summary['offline'] += 1
        elif row.get('code') == 'unknown' or row.get('state') == 'unknown':
            summary['unknown'] += 1     # 从未推送 != 离线 (Gemini 回归)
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
        if memberInfo and not transport.is_ws(remote) and row:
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
                [{'state': m['state'], 'deferred': m['deferred'],
                  'ok': m['state'] in ('done', 'applying')}
                 for m in members], [])}
@blueprint.route('/api/agent/federation/update-status', methods=['GET'])
def agentUpdateStatus():
    """全权主管查推送状态 (目标/当前 build、状态、失败原因、时间)。"""
    from modules.agent_api import requireAgentScope
    from modules.federation import update as fed_update, core as federation
    agent, err = requireAgentScope()
    if agent is None:
        return err
    return jsonify(statusView(federation.remotes(),
                              memberInfo=fed_update._memberInfo))
_jobs = {}              # key -> Thread (含启动中, Dot WS-4)
_jobStarting = set()
_jobResults = {}        # key -> 最近一次结果/异常文案 (update-status 旁证)
def startJob(key, fn):
    """后台线程跑推送 (含退避重试), 请求线程立即返回 (Gemini 回归 4:
    同步退避可达十余分钟堵死请求)。同 key 已在跑返回 False 不重复启动;
    结果落盘状态经 update-status 查, 这里只留最近结果供诊断/测试等待。"""
    with _lock:
        if key in _jobs:    # 启动中也算 in-flight, 登记即占位
            return False
        _jobStarting.add(key)
        def run():
            try:
                _jobResults[key] = {'ok': True, 'result': fn()}
            except Exception as exc:    # 后台失败不炸请求线程, 落日志+结果
                _log.warning('后台推送任务 %s 失败: %s', key, exc)
                _jobResults[key] = {'ok': False, 'error': str(exc)}
            finally:
                with _lock:
                    if _jobs.get(key) is threading.current_thread():
                        _jobs.pop(key, None)
        thread = threading.Thread(target=run, daemon=True,
                                  name='fed-push-%s' % key)
        _jobs[key] = thread
    try:
        thread.start()
    except Exception:
        with _lock:
            _jobs.pop(key, None); _jobStarting.discard(key)
        raise
    with _lock:
        _jobStarting.discard(key)
    return True
def jobRunning(key):
    with _lock: return key in _jobs
def jobResult(key): return _jobResults.get(key) or {}
def waitJobs(timeout=30):
    """等全部后台推送任务收尾 (测试/停机收尾用); 返回是否全收尾。"""
    deadline = time.time() + timeout
    while True:
        with _lock:
            alive = [t for t in _jobs.values() if t.is_alive()]
            starting = bool(_jobStarting)
        if not alive and not starting:
            return True
        if time.time() >= deadline:
            return False
        if starting and not alive:
            time.sleep(0.01)
        for thread in alive:
            thread.join(timeout=max(0.0, deadline - time.time()))
PUSH_WORKERS = max(1, min(8, int(os.environ.get(
    'DESKPORT_UPDATE_PUSH_WORKERS', '4'))))
def _pushOne(remote, build, codeRev, pushWs, pushPull, memberInfo):
    """单台推送 -> (kind, row): kind=result/skipped。pushAll 并发调用,
    状态落盘经 record 的锁串行化, 同成员并发由 _beginPush 守卫。"""
    if transport.is_ws(remote):
        payload, code, row = pushWithRetry(
            remote, lambda r=remote: pushWs(r), build, codeRev)
        if row.get('state') == 'offline':
            return 'skipped', {'id': remote['id'], 'name': remote['name'],
                               'reason': 'WS 成员离线（上线自动补推）',
                               'code': 'offline', 'state': 'offline'}
        return 'result', _resultRow(remote, row, payload, via='ws')
    info, why = memberInfo(remote)
    if why:
        record(remote, 'offline', build, codeRev, claim=True,
               lastError=why, attempts=0)
        return 'skipped', {'id': remote['id'], 'name': remote['name'],
                           'reason': why, 'code': 'unreachable',
                           'state': 'offline'}
    if info.get('enabled') is not True:
        record(remote, 'failed', build, codeRev, claim=True, attempts=0,
               lastError='成员未开启联邦更新',
               currentBuild=info.get('build') or '')
        return 'skipped', {'id': remote['id'], 'name': remote['name'],
                           'reason': '成员未开启联邦更新', 'code': 'disabled',
                           'state': 'failed'}
    payload, code, row = pushWithRetry(
        remote, lambda r=remote: pushPull(r), build, codeRev)
    row = record(remote, row.get('state') or 'failed', keepDone=True,
                 expectTarget=build, currentBuild=info.get('build') or '')
    return 'result', _resultRow(remote, row, payload.get('member'))
def pushAll(remotes, build, codeRev, pushWs, pushPull, memberInfo,
            workers=None):
    """update-all 编排: 有界并发 (线程池上限 PUSH_WORKERS, Gemini
    P1-2 串行改并发) WS/pull 分流、重试、落盘、分类汇总; 结果按
    remotes 原序返回。pushWs/pushPull(remote) -> (payload, code)。"""
    from concurrent.futures import ThreadPoolExecutor
    workers = PUSH_WORKERS if workers is None else max(1, workers)
    if len(remotes) <= 1 or workers == 1:
        outcomes = [_pushOne(r, build, codeRev, pushWs, pushPull, memberInfo)
                    for r in remotes]
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(remotes)),
                                thread_name_prefix='fed-push-all') as pool:
            outcomes = list(pool.map(
                lambda r: _pushOne(r, build, codeRev, pushWs, pushPull,
                                   memberInfo), remotes))
    results = [row for kind, row in outcomes if kind == 'result']
    skipped = [row for kind, row in outcomes if kind == 'skipped']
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
