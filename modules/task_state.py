# -*- coding: utf-8 -*-
"""任务状态机：唯一的状态集合、迁移表与派生标志。

任务字典里仍然存字符串（兼容前端与已有状态文件），但所有写入都经过
transition()，避免 store/runner/api 各自解释状态。
P1 台账治理：
- stateOf() 遇到未知状态字符串时返回 TaskState.UNKNOWN 并告警，不再静默回退 QUEUED；
- 不新增顶层 completed 状态，通过 waitingReason 子态拆分 waiting 语义并兼容旧节点。
"""
import logging
from enum import StrEnum

log = logging.getLogger('task-state')


class TaskState(StrEnum):
    QUEUED = 'queued'
    RUNNING = 'running'
    WAITING = 'waiting'
    PAUSED = 'paused'
    CLOSED = 'closed'
    FAILED = 'failed'
    CANCELLED = 'cancelled'
    INTERRUPTED = 'interrupted'
    UNKNOWN = 'unknown'


TRANSITIONS = {
    TaskState.QUEUED: {TaskState.RUNNING, TaskState.PAUSED, TaskState.FAILED,
                       TaskState.CANCELLED, TaskState.INTERRUPTED, TaskState.CLOSED},
    TaskState.RUNNING: {TaskState.WAITING, TaskState.PAUSED, TaskState.FAILED,
                        TaskState.CANCELLED, TaskState.CLOSED,
                        TaskState.INTERRUPTED},
    TaskState.WAITING: {TaskState.RUNNING, TaskState.PAUSED, TaskState.FAILED,
                        TaskState.CANCELLED, TaskState.CLOSED, TaskState.INTERRUPTED},
    TaskState.PAUSED: {TaskState.QUEUED, TaskState.RUNNING, TaskState.FAILED,
                       TaskState.CLOSED},
    TaskState.FAILED: {TaskState.QUEUED, TaskState.CLOSED},
    TaskState.CANCELLED: {TaskState.CLOSED},
    TaskState.INTERRUPTED: {TaskState.QUEUED, TaskState.CLOSED},
    TaskState.CLOSED: set(),
    TaskState.UNKNOWN: {TaskState.CLOSED},
}

CONTINUABLE = {TaskState.WAITING, TaskState.PAUSED}
RESUMABLE = {TaskState.FAILED, TaskState.INTERRUPTED}
TERMINAL = {TaskState.CLOSED, TaskState.FAILED, TaskState.CANCELLED}
WAITING_REASONS = ('delivered', 'awaiting_answer', 'needs_review', 'idle')


def stateOf(task):
    raw = (task or {}).get('status')
    if not raw:
        return TaskState.QUEUED
    try:
        return TaskState(raw)
    except ValueError:
        log.warning('未知任务状态 %r (%s)，按 unknown 处理而非回退 queued',
                    raw, (task or {}).get('id') or '')
        return TaskState.UNKNOWN


def isTerminal(task):
    return stateOf(task) in TERMINAL


def deriveWaitingReason(task):
    """推导 waiting 子态（不新增顶层 completed，兼容未写该字段的旧任务/旧节点）。

    优先级：
    1. awaiting_answer：存在未答问题（awaitingAnswer）或待批权限（pendingPermission）
    2. delivered：已提交结构化结果（resultCount>0）或产出结果文件（resultFiles）
    3. needs_review：显式标记 needs_review 或声明了 expects 但尚未提交结构化结果
    4. idle：其余纯闲置 waiting
    非 waiting 状态统一返回空串 ''。
    """
    if not isinstance(task, dict) or (task.get('status') or '') != TaskState.WAITING.value:
        return ''
    if task.get('awaitingAnswer') or task.get('pendingPermission'):
        return 'awaiting_answer'
    if int(task.get('resultCount') or 0) > 0 or bool(task.get('resultFiles')):
        return 'delivered'
    stored = str(task.get('waitingReason') or '').strip()
    if stored in WAITING_REASONS:
        return stored
    if task.get('expects') and (task.get('stopReason') or '') == 'end_turn':
        return 'needs_review'
    return 'idle'


def transition(task, to, reason=''):
    """迁移任务状态；非法迁移只告警，不中断业务流程。"""
    target = TaskState(to) if not isinstance(to, TaskState) else to
    current = stateOf(task)
    if current is target:
        task['status'] = target.value
        return target
    if target not in TRANSITIONS.get(current, set()):
        log.warning('非法任务状态迁移 %s -> %s (%s)', current.value, target.value,
                    reason or task.get('id') or '')
    task['status'] = target.value
    return target


def canContinue(task):
    return stateOf(task) in CONTINUABLE and bool((task or {}).get('sessionId'))


def canResume(task):
    return stateOf(task) in RESUMABLE and bool((task or {}).get('sessionId'))
