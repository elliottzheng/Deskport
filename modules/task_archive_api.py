# -*- coding: utf-8 -*-
"""P1 台账与磁盘卫生 API 路由：分页/过滤/全量统计、冷归档查询与触发、批量关闭（默认 dryRun）、磁盘用量与清理。"""
from flask import Blueprint, g, jsonify, request

from modules import disk_hygiene, meta, task_archive, task_state
from modules import tasks_store as store

blueprint = Blueprint('task_archive', __name__)


def _actor():
    return str(getattr(g, 'agentTokenName', '') or '网页')


def _parseInt(val, default, lo, hi):
    if val in (None, ''):
        return default
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def buildTaskListResponse(args, agent_lead, node_loads_fn, max_running_fn):
    """构建 GET /api/tasks 响应（保留既有兼容字段，补充全量 total/statusCounts/分页与截断强提示）。"""
    store.repo.load()
    full = args.get('full') == '1'
    leadArg = (args.get('lead') or '').strip()
    if leadArg == 'me':
        leadArg = str(agent_lead or '')
        if not leadArg:
            return {'error': 'lead=me 需要当前令牌先绑总管；'
                             '没有就传 lead=<总管id> 或不传 lead'}, 400
    with store.repo.lock:
        active_items = sorted(store.repo.list(), key=lambda x: -float(x.get('createdAt') or 0))
    running = sum(1 for t in active_items if t.get('status') == 'running')
    queued = sum(1 for t in active_items if t.get('status') == 'queued')
    items = list(active_items)
    if args.get('includeArchive') == '1':
        archived, _files = task_archive.loadArchivedTasks()
        seen = {t.get('id') for t in items}
        items.extend(t for t in archived if t.get('id') not in seen)
        items.sort(key=lambda x: -float(x.get('createdAt') or 0))
    if leadArg:
        items = [t for t in items if (t.get('lead') or '') == leadArg]
    items = task_archive.filterTasks(
        items,
        status=args.get('status') or '',
        waiting_reason=args.get('waitingReason') or '',
        node=args.get('node') or '',
        q=args.get('q') or '',
    )
    if args.get('resumePending') == '1':
        items = [t for t in items if t.get('resumePendingConfirm')]
    stale_raw = args.get('staleDays')
    if (stale_raw not in (None, '')) or args.get('stale') == '1':
        try:
            stale_days = float(stale_raw) if stale_raw not in (None, '') else 7.0
        except (TypeError, ValueError):
            stale_days = 7.0
        import time as _t
        cutoff = _t.time() - max(0.0, stale_days) * 86400.0
        items = [
            t for t in items
            if (t.get('status') or '') not in ('closed', 'failed', 'cancelled')
            and float(t.get('lastActiveAt') or t.get('startedAt') or t.get('createdAt') or 0) <= cutoff
        ]
    # 全量口径统计（在分页切片前完成，sum(statusCounts.values()) == total）
    statusCounts = {}
    waitingReasonCounts = {}
    for t in items:
        st = t.get('status') or 'unknown'
        statusCounts[st] = statusCounts.get(st, 0) + 1
        if st == 'waiting':
            wr = task_state.deriveWaitingReason(t) or 'idle'
            waitingReasonCounts[wr] = waitingReasonCounts.get(wr, 0) + 1
    total = len(items)
    pageLimit = _parseInt(args.get('limit'), 50, 1, 500)
    offset = _parseInt(args.get('offset'), 0, 0, max(0, total))
    page = items[offset:offset + pageLimit]
    tasks = []
    for t in page:
        s = store.repo.summary(t) if full else store.repo.summaryBrief(t)
        if t.get('_archived'):
            s['archived'] = True
        tasks.append(s)
    truncated = (offset + len(tasks)) < total
    notice = (
        '仅返回 %d/%d 条（offset=%d），结果已截断；请使用 offset/limit 分页或 status/waitingReason 过滤'
        % (len(tasks), total, offset)
    ) if truncated else ''
    return {
        'tasks': tasks, 'running': running, 'queued': queued,
        'limit': max_running_fn(),
        'total': total, 'activeTotal': len(active_items),
        'returned': len(tasks), 'offset': offset, 'pageLimit': pageLimit,
        'truncated': truncated, 'truncationNotice': notice,
        'statusCounts': statusCounts, 'waitingReasonCounts': waitingReasonCounts,
        'nodes': node_loads_fn(active_items),
        'countScope': 'per-node（并发上限按执行点各自约束，nodes[] 为实数；limit 为缺省上限）',
    }, 200


@blueprint.route('/api/tasks/archive', methods=['GET'])
def listArchivedRoute():
    store.repo.load()
    res = task_archive.listArchived(
        status=request.args.get('status') or '',
        waiting_reason=request.args.get('waitingReason') or '',
        node=request.args.get('node') or '',
        q=request.args.get('q') or '',
        limit=_parseInt(request.args.get('limit'), 50, 1, 500),
        offset=_parseInt(request.args.get('offset'), 0, 0, 1000000),
    )
    return jsonify(res)


@blueprint.route('/api/tasks/archive/run', methods=['POST'])
def runArchiveRoute():
    data = request.get_json(force=True, silent=True) or {}
    dry_run = bool(data.get('dryRun', True))
    do_auto = bool(data.get('autoArchive', True))
    do_cold = bool(data.get('coldArchive', True))
    res = task_archive.runOnce(
        dry_run=dry_run, do_auto=do_auto, do_cold=do_cold,
        actor=_actor(), ip=request.remote_addr or '',
    )
    return jsonify(res)


@blueprint.route('/api/tasks/bulk-close', methods=['POST'])
def bulkCloseRoute():
    data = request.get_json(force=True, silent=True) or {}
    dry_run = bool(data.get('dryRun', True))
    older = data.get('olderThanDays')
    if older not in (None, ''):
        try:
            older = float(older)
        except (TypeError, ValueError):
            return jsonify({'error': 'olderThanDays 必须是数字'}), 400
    else:
        older = None
    ids = data.get('ids')
    if ids is not None and not isinstance(ids, list):
        return jsonify({'error': 'ids 必须是数组'}), 400
    try:
        res = task_archive.bulkClose(
            ids=ids,
            status=data.get('status') or '',
            waiting_reason=data.get('waitingReason') or '',
            older_than_days=older,
            node=data.get('node') or '',
            lead=data.get('lead') or '',
            dry_run=dry_run,
            force=bool(data.get('force', False)),
            actor=_actor(),
            ip=request.remote_addr or '',
        )
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify(res)


@blueprint.route('/api/tasks/disk-usage', methods=['GET'])
def tasksDiskUsageRoute():
    return jsonify(disk_hygiene.diskUsage())


@blueprint.route('/api/tasks/disk-hygiene', methods=['POST'])
def tasksDiskHygieneRoute():
    store.repo.load()
    data = request.get_json(force=True, silent=True) or {}
    dry_run = bool(data.get('dryRun', True))
    tasks = {t['id']: t for t in store.repo.list() if t.get('id')}
    res = disk_hygiene.runOnce(
        tasks_by_id=tasks, current_build=meta.BUILD, dry_run=dry_run,
    )
    return jsonify(res)
