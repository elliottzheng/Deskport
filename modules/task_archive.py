# -*- coding: utf-8 -*-
"""P1 台账与积压治理：终态冷归档 + 自动归档巡检 + 批量关闭。

1. 终态冷归档：closed/failed/cancelled 超 30 天（或活台账 >300 条按最旧终态溢出）
   迁 state/archive/agent_tasks-YYYYMM.json；先原子写归档+fsync，成功后再删活台账。
2. 自动归档巡检（默认关闭 taskAutoArchiveEnabled=False，显式开启后执行）：
   waiting(delivered)>7d（提前 24h inbox 预告，任务续聊/活动后预告清零重新计时）、
   纯闲置 waiting>14d、无审批 paused>30d 自动关闭；豁免判定 fail-closed。
3. 批量关闭：默认 dryRun=True，禁止关闭 running/queued，无任何筛选条件直接拒绝。
"""
import datetime
import glob
import json
import logging
import os
import time

import config
from modules import (events, leads_inbox, state_owner, task_events, task_node,
                     task_state)
from modules import tasks_store as store

log = logging.getLogger('task-archive')

DEFAULT_COLD_ARCHIVE_DAYS = 30.0
DEFAULT_ACTIVE_MAX_COUNT = 300
DEFAULT_DELIVERED_DAYS = 7.0
DEFAULT_DELIVERED_NOTICE_HOURS = 24.0
DEFAULT_IDLE_WAITING_DAYS = 14.0
DEFAULT_STALLED_PAUSED_DAYS = 30.0
SWEEP_INTERVAL_SEC = 6 * 3600
BOOT_DELAY_SEC = 300
ACTIVE_PROTECTED_STATUSES = ('running', 'queued')

_bootAt = time.time()
_lastSweepAt = 0.0


def _cfgNum(key, default, as_int=False):
    val = config.load().get(key)
    try:
        return default if val is None else (max(1, int(val)) if as_int else max(0.0, float(val)))
    except (TypeError, ValueError):
        return default


def enabled():
    """自动归档巡检默认关闭（False），需在 config.json 显式设为 True 才执行定时自动关闭。"""
    return bool(config.load().get('taskAutoArchiveEnabled', False))


def coldArchiveDays(): return _cfgNum('taskColdArchiveDays', DEFAULT_COLD_ARCHIVE_DAYS)
def activeMaxCount(): return _cfgNum('taskActiveMaxCount', DEFAULT_ACTIVE_MAX_COUNT, as_int=True)
def deliveredDays(): return _cfgNum('taskAutoCloseDeliveredDays', DEFAULT_DELIVERED_DAYS)
def deliveredNoticeHours(): return _cfgNum('taskAutoCloseDeliveredNoticeHours', DEFAULT_DELIVERED_NOTICE_HOURS)
def idleWaitingDays(): return _cfgNum('taskAutoCloseIdleWaitingDays', DEFAULT_IDLE_WAITING_DAYS)
def stalledPausedDays(): return _cfgNum('taskAutoCloseStalledPausedDays', DEFAULT_STALLED_PAUSED_DAYS)


def archiveDir():
    return os.path.join(os.path.dirname(store.storePath()), 'archive')


def _refTs(task):
    return max(float(task.get(k) or 0) for k in ('lastActiveAt', 'endedAt', 'startedAt', 'createdAt'))


def _bucketName(ts):
    dt = datetime.datetime.fromtimestamp(ts if ts > 0 else time.time(), tz=datetime.timezone.utc)
    return 'agent_tasks-%s.json' % dt.strftime('%Y%m')


def _activeWorkitemIds():
    """返回非终态工作项 ID 集合；查询异常时返回 None（由调用方 fail-closed 豁免）。"""
    try:
        from modules import workitem_state, workitem_store
        workitem_store.repo.load()
        return {str(wi.get('id') or '').strip() for wi in workitem_store.repo.list()
                if (wi.get('state') or '') not in workitem_state.TERMINAL and wi.get('id')}
    except Exception as e:
        log.warning('active workitems query failed (fail-closed): %s', e)
        return None


def exemptionReason(task, activeWorkitems=None):
    """返回豁免原因；空串表示不豁免。任何检查异常一律 fail-closed 返回豁免原因。"""
    try:
        tid = str(task.get('id') or '')
        if store.repo.runningClient(tid) is not None or task.get('resuming'):
            return 'running_session'
        if task.get('pendingPermission'):
            return 'pendingPermission'
        if task.get('awaitingAnswer') or task_state.deriveWaitingReason(task) == 'awaiting_answer':
            return 'awaitingAnswer'
        if task.get('messageQueue'):
            return 'non_empty_queue'
        wid = str(task.get('workItemId') or '').strip()
        if wid:
            active = _activeWorkitemIds() if activeWorkitems is None else activeWorkitems
            if active is None:
                return 'exemption_check_failed:workitems'
            if wid in active:
                return 'active_workitem'
        return ''
    except Exception as e:
        log.warning('exemption check error (fail-closed) for %s: %s', (task or {}).get('id') or '', e)
        return 'exemption_check_failed'


def _closeForArchive(task, now, reason, actor='system', ip=''):
    with store.repo.lock:
        task_state.transition(task, task_state.TaskState.CLOSED, reason)
        task['endedAt'] = task.get('endedAt') or now
        task['closedByUser'], task['pausedBy'], task['waitingReason'] = False, '', ''
        task['resumePendingConfirm'], task['autoArchiveWarnedAt'] = False, 0
        task['autoArchivedAt'], task['autoArchiveReason'] = now, reason
        store.repo.save()
    store.repo.append_event(task, 'status', text='任务已自动归档关闭（原因：%s）' % reason)
    events.log('agent.task.auto_archive', actor, 'ok',
               '%s reason=%s' % (task.get('id') or '', reason), ip)


def autoArchiveSweep(now=None, dry_run=False, actor='system', ip=''):
    """自动归档巡检：delivered>7d(含24h预告) / idle waiting>14d / paused>30d。"""
    now = float(now if now is not None else time.time())
    store.repo.load()
    d_days, n_hours = deliveredDays(), deliveredNoticeHours()
    w_days, p_days = idleWaitingDays(), stalledPausedDays()
    active_wi = _activeWorkitemIds()
    report = {'dryRun': bool(dry_run), 'warned': [], 'closed': [],
              'pendingNotice': [], 'exempt': []}
    if not dry_run and not state_owner.writable():
        report['skipped'] = 'read_only_owner'
        return report
    for task in list(store.repo.list()):
        st = task.get('status') or ''
        if st not in ('waiting', 'paused'):
            continue
        tid = task.get('id') or ''
        ex = exemptionReason(task, active_wi)
        if ex:
            report['exempt'].append({'id': tid, 'status': st, 'reason': ex})
            continue
        ref = _refTs(task)
        idle_days = max(0.0, (now - ref) / 86400.0) if ref > 0 else 0.0
        warn_at = float(task.get('autoArchiveWarnedAt') or 0)
        if warn_at > 0 and ref > warn_at:
            warn_at = 0.0
            if not dry_run:
                with store.repo.lock:
                    task['autoArchiveWarnedAt'] = 0
                    store.repo.save()
        if st == 'waiting':
            wr = task_state.deriveWaitingReason(task)
            if wr == 'delivered':
                notice_start = max(0.0, d_days - n_hours / 24.0)
                if idle_days >= d_days and warn_at > 0 and (now - warn_at) >= n_hours * 3600.0:
                    report['closed'].append({'id': tid, 'reason': 'waiting_delivered_expired',
                                             'idleDays': round(idle_days, 2)})
                    if not dry_run:
                        _closeForArchive(task, now, 'waiting_delivered_expired', actor, ip)
                elif idle_days >= notice_start and warn_at <= 0:
                    report['warned'].append({'id': tid, 'idleDays': round(idle_days, 2),
                                             'noticeHours': n_hours})
                    if not dry_run:
                        with store.repo.lock:
                            task['autoArchiveWarnedAt'] = now
                            store.repo.save()
                        leads_inbox.emit(
                            task, 'notice',
                            '任务 %s（已交付，空闲 %.1f 天）将于 %.0f 小时后自动归档关闭，'
                            '如需保留请发送消息或及时验收。' % (tid[:8], idle_days, n_hours))
                        events.log('agent.task.auto_archive_notice', actor, 'ok',
                                   '%s idleDays=%.2f' % (tid, idle_days), ip)
                elif idle_days >= notice_start and warn_at > 0:
                    report['pendingNotice'].append({'id': tid, 'warnedAt': warn_at})
            elif idle_days >= w_days:
                report['closed'].append({'id': tid, 'reason': 'waiting_idle_expired',
                                         'idleDays': round(idle_days, 2)})
                if not dry_run:
                    _closeForArchive(task, now, 'waiting_idle_expired', actor, ip)
        elif st == 'paused' and idle_days >= p_days:
            report['closed'].append({'id': tid, 'reason': 'paused_stalled_expired',
                                     'idleDays': round(idle_days, 2)})
            if not dry_run:
                _closeForArchive(task, now, 'paused_stalled_expired', actor, ip)
    return report


def _writeArchiveBucket(path, bucket_tasks):
    """原子合并写入单月归档 JSON（幂等去重 + fsync + replace）。"""
    existing = {}
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError('archive file is not a JSON object: %s' % path)
        existing = raw
    existing.update(task_events.metaSnapshot(bucket_tasks))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = '%s.%d.tmp' % (path, os.getpid())
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(existing, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def coldArchive(now=None, dry_run=False, actor='system', ip=''):
    """终态冷归档：>30d 终态或活台账超 300 条时的最旧终态迁 archive/agent_tasks-YYYYMM.json。

    严格先写归档并落盘，再从活台账删除；任何桶写失败均保留活台账不丢数据。
    """
    now = float(now if now is not None else time.time())
    store.repo.load()
    days, max_active = coldArchiveDays(), activeMaxCount()
    with store.repo.lock:
        all_tasks = list(store.repo.list())
    total_active = len(all_tasks)
    terminal = [t for t in all_tasks if task_state.isTerminal(t)]
    selected = {}
    for t in terminal:
        ref = _refTs(t)
        if ref > 0 and ((now - ref) / 86400.0) >= days:
            selected[t['id']] = t
    remaining_active = total_active - len(selected)
    if remaining_active > max_active:
        overflow = remaining_active - max_active
        rest_term = sorted([t for t in terminal if t['id'] not in selected], key=_refTs)
        for t in rest_term[:overflow]:
            selected[t['id']] = t
    buckets = {}
    for tid, t in selected.items():
        buckets.setdefault(_bucketName(_refTs(t)), {})[tid] = t
    report = {'dryRun': bool(dry_run), 'activeBefore': total_active,
              'selectedCount': len(selected), 'archivedIds': [],
              'buckets': {k: len(v) for k, v in buckets.items()}, 'errors': []}
    if dry_run or not selected:
        report['archivedIds'] = sorted(selected.keys())
        return report
    if not state_owner.writable():
        report['skipped'] = 'read_only_owner'
        return report
    adir, written_ids = archiveDir(), []
    for bname, btasks in buckets.items():
        bpath = os.path.join(adir, bname)
        try:
            _writeArchiveBucket(bpath, btasks)
            written_ids.extend(btasks.keys())
        except Exception as e:
            log.error('cold archive write failed (%s): %s', bpath, e)
            report['errors'].append({'bucket': bname, 'error': str(e)})
    if written_ids:
        with store.repo.lock:
            for tid in written_ids:
                dict.pop(store.repo.tasks, tid, None)
            store.repo.save()
        events.log('agent.task.cold_archive', actor, 'ok',
                   'archived=%d buckets=%s' % (len(written_ids), ','.join(sorted(buckets))), ip)
    report['archivedIds'] = sorted(written_ids)
    report['activeAfter'] = len(store.repo.tasks)
    return report


def _iterArchiveFiles():
    adir = archiveDir()
    return sorted(glob.glob(os.path.join(adir, 'agent_tasks-*.json')), reverse=True) if os.path.isdir(adir) else []


def loadArchivedTasks():
    """加载全部冷归档任务字典列表（去重，按 createdAt 倒序）。"""
    seen, files = {}, _iterArchiveFiles()
    for path in files:
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                for tid, task in data.items():
                    if isinstance(task, dict) and tid not in seen:
                        t = dict(task)
                        t.setdefault('id', tid)
                        t['_archived'] = True
                        seen[tid] = t
        except (OSError, ValueError) as e:
            log.warning('read archive failed (%s): %s', path, e)
    return sorted(seen.values(), key=lambda x: -float(x.get('createdAt') or 0)), files


def listArchived(status='', waiting_reason='', node='', q='', limit=50, offset=0):
    items, files = loadArchivedTasks()
    items = filterTasks(items, status=status, waiting_reason=waiting_reason, node=node, q=q)
    total = len(items)
    lim = max(1, min(500, int(limit or 50)))
    off = max(0, int(offset or 0))
    page = items[off:off + lim]
    summaries = [dict(store.repo.summaryBrief(t), archived=True) for t in page]
    return {
        'tasks': summaries, 'total': total, 'returned': len(summaries),
        'offset': off, 'pageLimit': lim, 'truncated': (off + len(summaries)) < total,
        'archiveFiles': [os.path.basename(p) for p in files],
    }


def getArchived(task_id):
    for path in _iterArchiveFiles():
        try:
            data = json.loads(open(path, encoding='utf-8').read())
            if isinstance(data, dict) and isinstance(data.get(task_id), dict):
                return dict(data[task_id], id=data[task_id].get('id') or task_id)
        except (OSError, ValueError):
            continue
    return None


def filterTasks(items, status='', waiting_reason='', node='', q=''):
    statuses = {s.strip() for s in str(status or '').split(',') if s.strip()}
    reasons = {r.strip() for r in str(waiting_reason or '').split(',') if r.strip()}
    node_f = str(node or '').strip()
    q_low = str(q or '').strip().lower()
    out = []
    for t in items:
        if (statuses and (t.get('status') or '') not in statuses) or (
                reasons and task_state.deriveWaitingReason(t) not in reasons) or (
                node_f and task_node.of(t) != node_f):
            continue
        if q_low and q_low not in (' '.join([
                str(t.get('id') or ''), str(t.get('title') or ''),
                str(t.get('lastText') or '')[:200], str(t.get('workItemId') or '')]).lower()):
            continue
        out.append(t)
    return out


def bulkClose(ids=None, status='', waiting_reason='', older_than_days=None,
              node='', lead='', dry_run=True, force=False, now=None,
              actor='system', ip=''):
    """批量关闭任务（默认 dry_run=True；无筛选条件拒绝；running/queued 永不关闭）。"""
    id_set = {str(x).strip() for x in (ids or []) if str(x).strip()}
    has_filter = bool(id_set or str(status or '').strip()
                      or str(waiting_reason or '').strip()
                      or older_than_days is not None
                      or str(node or '').strip() or str(lead or '').strip())
    if not has_filter:
        raise ValueError('批量关闭必须至少指定一个筛选条件（ids/status/waitingReason/olderThanDays/node/lead），拒绝全量误关')
    now = float(now if now is not None else time.time())
    store.repo.load()
    items = list(store.repo.list())
    if id_set:
        items = [t for t in items if t.get('id') in id_set]
    else:
        if lead:
            items = [t for t in items if (t.get('lead') or '') == lead]
        items = filterTasks(items, status=status, waiting_reason=waiting_reason, node=node)
        if older_than_days is not None:
            cutoff = float(older_than_days)
            items = [t for t in items if ((now - _refTs(t)) / 86400.0) >= cutoff]
    active_wi = _activeWorkitemIds()
    closed, skipped, exempt = [], [], []
    for t in items:
        tid, st = t.get('id') or '', t.get('status') or ''
        if st in ACTIVE_PROTECTED_STATUSES:
            skipped.append({'id': tid, 'status': st, 'reason': 'active_status_not_allowed'})
            continue
        if st == 'closed':
            skipped.append({'id': tid, 'status': st, 'reason': 'already_closed'})
            continue
        ex = exemptionReason(t, active_wi)
        if ex and not force:
            exempt.append({'id': tid, 'status': st, 'reason': ex})
            continue
        closed.append({'id': tid, 'prevStatus': st,
                       'waitingReason': task_state.deriveWaitingReason(t)})
        if not dry_run:
            _closeForArchive(t, now, 'bulk_close', actor, ip)
    if not dry_run and closed:
        events.log('agent.task.bulk_close', actor, 'ok',
                   'count=%d ids=%s' % (len(closed), ','.join(x['id'][:8] for x in closed[:10])), ip)
    return {'dryRun': bool(dry_run), 'totalMatched': len(items),
            'closedCount': len(closed), 'closed': closed,
            'exempt': exempt, 'skipped': skipped}


def runOnce(now=None, dry_run=False, do_auto=True, do_cold=True, actor='system', ip=''):
    now = float(now if now is not None else time.time())
    out = {'dryRun': bool(dry_run), 'at': now}
    if do_auto: out['autoArchive'] = autoArchiveSweep(now=now, dry_run=dry_run, actor=actor, ip=ip)
    if do_cold: out['coldArchive'] = coldArchive(now=now, dry_run=dry_run, actor=actor, ip=ip)
    return out


def tick(now=None):
    global _lastSweepAt
    if not enabled(): return None
    now = float(now if now is not None else time.time())
    if now - _bootAt < BOOT_DELAY_SEC or (_lastSweepAt and (now - _lastSweepAt) < SWEEP_INTERVAL_SEC):
        return None
    _lastSweepAt = now
    return runOnce(now=now, dry_run=False)
