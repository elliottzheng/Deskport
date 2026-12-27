# -*- coding: utf-8 -*-
"""P2 外部智能体减负 API 路由：
- GET  /api/tasks/resume-pending                 列出 >24h 待确认续接队列
- POST /api/tasks/<taskId>/resume-pending/action 一键确认续接或关闭
- GET  /api/tasks/policy-presets                 查看 default+安全白名单模板
- GET  /api/agent/ops/summary                    一站式节点/任务/磁盘/分层链路摘要
- GET  /api/system/ops-summary                   Web 会话同口径别名
"""
import time

from flask import Blueprint, g, jsonify, request

from modules import events, ops_summary, task_policy_preset, task_resume_guard, task_state
from modules import tasks_store as store

blueprint = Blueprint('task_p2', __name__)


def _actor():
    return str(getattr(g, 'agentTokenName', '') or '网页')


def _pending_item(task, now):
    idle_h = task.get('resumePendingIdleHours')
    if idle_h is None:
        idle_h = round(task_resume_guard.idleHours(task, now), 2)
    return {
        'id': task.get('id') or '',
        'title': task.get('title') or '',
        'status': task.get('status') or '',
        'waitingReason': task_state.deriveWaitingReason(task),
        'node': task.get('node') or 'local',
        'lead': task.get('lead') or '',
        'mode': task.get('mode') or 'default',
        'resumePendingConfirm': bool(task.get('resumePendingConfirm')),
        'resumePendingAt': float(task.get('resumePendingAt') or 0),
        'idleHours': float(idle_h),
        'lastActiveAt': float(task.get('lastActiveAt') or task.get('createdAt') or 0),
    }


@blueprint.route('/api/tasks/resume-pending', methods=['GET'])
def listResumePendingRoute():
    """显式列出 >24h 待确认续接队列；可选 includeStalePaused=1 一并列出超限 paused 任务。"""
    store.repo.load()
    now = time.time()
    include_stale = request.args.get('includeStalePaused') == '1'
    readonly_h = task_resume_guard.readonlyHours()
    with store.repo.lock:
        all_tasks = list(store.repo.list())
    out = []
    for t in all_tasks:
        st = t.get('status') or ''
        if st in ('closed', 'failed', 'cancelled'):
            continue
        if t.get('resumePendingConfirm'):
            out.append(_pending_item(t, now))
        elif include_stale and st == 'paused' and task_resume_guard.idleHours(t, now) >= readonly_h:
            out.append(_pending_item(t, now))
    out.sort(key=lambda x: -float(x.get('idleHours') or 0))
    return jsonify({
        'tasks': out,
        'total': len(out),
        'maxIdleHours': task_resume_guard.maxIdleHours(),
        'readonlyHours': readonly_h,
    })


@blueprint.route('/api/tasks/<taskId>/resume-pending/action', methods=['POST'])
def resumePendingActionRoute(taskId):
    """对 >24h 待确认续接任务执行一键续接（resume）或关闭（close）。"""
    store.repo.load()
    data = request.get_json(force=True, silent=True) or {}
    action = str(data.get('action') or '').strip().lower()
    if action not in ('resume', 'close'):
        return jsonify({'error': 'action 只能是 resume 或 close'}), 400
    task = store.repo.get(taskId)
    if task is None:
        return jsonify({'error': '任务不存在'}), 404
    st = task.get('status') or ''
    if st in ('closed', 'failed', 'cancelled'):
        return jsonify({'error': '任务已处于终态 (%s)，无需再处理' % st}), 409
    actor = _actor()
    now = time.time()
    if action == 'close':
        with store.repo.lock:
            task['status'] = 'closed'
            task['closedByUser'] = True
            task['closedReason'] = 'resume-pending-closed'
            task['pausedBy'] = ''
            task['resumePendingConfirm'] = False
            task['waitingReason'] = ''
            task['autoArchiveWarnedAt'] = 0
            task['endedAt'] = now
            store.repo.save()
        store.repo.append_event(task, 'status', text='待确认续接任务已由 %s 关闭' % actor)
        events.log('agent.task.resume_pending_close', taskId, 'ok',
                   'by=%s' % actor, request.remote_addr or '')
        return jsonify({'ok': True, 'action': 'close',
                        'task': store.repo.summaryBrief(task)})

    # action == 'resume'
    if st in ('running', 'queued'):
        return jsonify({'error': '任务已在运行或排队中 (%s)' % st}), 409
    req_mode = str(data.get('mode') or 'default').strip().lower()
    if req_mode not in ('default', 'readonly', 'auto'):
        return jsonify({'error': 'mode 只能是 default / readonly / auto'}), 400
    text = str(data.get('text') or '').strip() or (
        task_resume_guard.READONLY_RESUME_TEXT if req_mode == 'readonly'
        else '已人工确认续接，请先核对当前工作区状态后继续。'
    )
    with store.repo.lock:
        task['resumePendingConfirm'] = False
        task['pausedBy'] = ''
        task['autoArchiveWarnedAt'] = 0
        task['resumeConfirmedAt'] = now
        task['resumeConfirmedBy'] = actor
        task['_wakeSource'] = 'user'
        if req_mode == 'readonly':
            task['mode'] = 'default'
            task['_resumeGuard'] = 'readonly'
        else:
            task['mode'] = req_mode
            task.pop('_resumeGuard', None)
        store.repo.save()
    events.log('agent.task.resume_pending_confirm', taskId, 'ok',
               'by=%s mode=%s' % (actor, req_mode), request.remote_addr or '')
    from modules import tasks_api
    payload, code = tasks_api.deliverMessage(taskId, text, mode='queue')
    if code >= 400:
        return jsonify(payload), code
    return jsonify({'ok': True, 'action': 'resume', 'mode': req_mode,
                    'delivery': payload, 'task': store.repo.summaryBrief(task)})


@blueprint.route('/api/tasks/policy-presets', methods=['GET'])
def policyPresetsRoute():
    return jsonify(task_policy_preset.listPresets())


@blueprint.route('/api/agent/ops/summary', methods=['GET'])
@blueprint.route('/api/system/ops-summary', methods=['GET'])
def opsSummaryRoute():
    probe = request.args.get('probe') == '1'
    return jsonify(ops_summary.buildSummary(probe=probe))
