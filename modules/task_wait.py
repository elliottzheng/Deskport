# -*- coding: utf-8 -*-
"""任务阻塞等待：R4-3 阻塞响应 + R4-12 断线续接的精炼快照。

从 tasks_api 拆出（结构门禁：tasks_api 是存量例外，只许变短）。本模块只
读任务/事件并等唤醒，不写任务状态；路由仍在 tasks_api。

阻塞实现：app.run(threaded=True)，每个等待请求占一个工作线程，
线程在 repo.evCond 上整体放锁休眠（事件驱动唤醒，无忙等）；
单用户场景等待方是个位数，不构成线程池压力。
"""
import json
import os
import threading
import time

from modules import task_activity
from modules import tasks_store as store

WAIT_ENDERS = ('waiting', 'failed', 'closed', 'cancelled')

# 长轮询并发上限（Neon P1-2）：job status?wait / inbox/wait 共用一把
# 信号量，满则 503 long_wait_busy，不许少量并发打满 Flask 线程池。
MAX_LONG_WAIT = 32
LONG_WAIT_SEMAPHORE = threading.BoundedSemaphore(MAX_LONG_WAIT)


def tryAcquireLongWait():
    return LONG_WAIT_SEMAPHORE.acquire(blocking=False)


def releaseLongWait():
    try:
        LONG_WAIT_SEMAPHORE.release()
    except ValueError:
        pass


def parseWaitSeconds(value, cap=600):
    """"wait": <秒> → 1..cap 的整数或 None（不等待）。

    0/负数/非数字都不等待——查询串 '0' 与 JSON 0 同结果（批次 P3b 前 '0'
    会落进 max(1, …) 白等 1s，inbox 复用本函数时实测复现）。
    """
    if value in (None, '', False):
        return None
    try:
        secs = int(value)
    except (TypeError, ValueError):
        return None
    if secs <= 0:
        return None
    return min(secs, cap)


# 旧名别名：tasks_api/worklines_api 存量引用（批次 P3b 公开化，接缝表登记不变）
_parseWaitSeconds = parseWaitSeconds


def _lastAssistantAfter(task, after):
    """after 之后最后一条 assistant 的全文——事件卡里 text 截到 MAX_TEXT，
    全文只在 jsonl 流水里，读文件拿完整版。"""
    text = ''
    path = store.repo.log_path(task)
    if os.path.isfile(path):
        try:
            with open(path, encoding='utf-8') as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if obj.get('seq', 0) > after and obj.get('type') == 'assistant' \
                            and obj.get('text'):
                        text = obj['text']
        except OSError:
            pass
    if not text:
        with store.repo.lock:
            for e in reversed(task.get('events', [])):
                if e.get('seq', 0) > after and e.get('type') == 'assistant' \
                        and e.get('text'):
                    text = e['text']
                    break
    return text


def _waitSnapshot(task, after, ignorePending=None):
    """wait 响应的精炼快照：不带事件全集，只带调用方决策所需。"""
    with store.repo.lock:
        events = [e for e in task.get('events', []) if e.get('seq', 0) > after]
        stats = {'events': len(events),
                 'tools': sum(1 for e in events if e.get('type') == 'tool'),
                 'autoApproved': sum(1 for e in events
                                     if e.get('type') == 'auto_approved'),
                 # 2026-11-14 外部智能体反馈 P0-2：自动拒绝（含后台幽灵审批）之前
                 # 在执行方眼里是"无声无息丢一轮"，主控至少要在轮末统计里看见次数
                 'autoDenied': sum(1 for e in events
                                   if e.get('type') == 'auto_denied'),
                 'errors': sum(1 for e in events if e.get('type') == 'error')}
        status = task.get('status') or 'queued'
        pendingPerm = task.get('pendingPermission') or ''
        agent = store.repo.agentOf(task['id'])
        perm = (agent.get('perm') or {}) if agent else {}
        pending = None
        if pendingPerm and pendingPerm != ignorePending:
            if perm.get('requestId') == pendingPerm:
                pending = {'requestId': pendingPerm,
                           'callId': perm.get('callId') or '',
                           'name': perm.get('title') or '',
                           'args': perm.get('args'),
                           'options': perm.get('options') or []}
            else:
                # perm 记账与 pendingPermission 标记不一致（fork/接手链路上
                # 曾实测漏报：标记在、perm 没了 → wait 空等到超时）。规格 R4-3b
                # #1：只要标记是 live 的就如实回报 pending，内容从最近一条
                # 同 id 的 permission_request 事件重建。只认 liveFrom 水位线
                # 之后的事件（R4-5a #3）：回放窗口的旧审批不是 live 的
                liveFrom = task.get('liveFrom', 0)
                lastReq = None
                for e in reversed(task.get('events', [])):
                    if e.get('seq', 0) < liveFrom:
                        break
                    if e.get('type') == 'permission_request' \
                            and str(e.get('requestId') or '') == pendingPerm:
                        lastReq = e
                        break
                if lastReq:
                    pending = {'requestId': pendingPerm,
                               'callId': lastReq.get('callId') or '',
                               'name': lastReq.get('name') or lastReq.get('title') or '',
                               'args': lastReq.get('args') or '',
                               'options': lastReq.get('options') or []}
        lastSeq = task.get('seq', 0)
        error = task.get('error', '')
    # taskId 必须在所有 wait 响应里（R4 复测缺陷：调用方拿不到自己刚建的任务）
    return {'taskId': task.get('id') or '',
            'status': 'permission' if pending else status,
            'finalText': _lastAssistantAfter(task, after),
            'pending': pending, 'stats': stats,
            'lastSeq': lastSeq, 'error': error,
            # M2（6a08eddc）：活性摘要——执行方在干什么不用再拉全量 events
            # 自己解析（当前工具/终稿预览/最后事件时间/空轮计数/可用内存）
            'activity': task_activity.snapshot(task)}


def _pendingSeq(task, requestId):
    with store.repo.lock:
        for event in reversed(task.get('events') or []):
            if event.get('type') == 'permission_request' \
                    and str(event.get('requestId') or '') == str(requestId or ''):
                return int(event.get('seq') or 0)
        return int(task.get('seq') or 0)


def _pendingCovered(task, after, snap):
    return bool(snap.get('pending')
                and _pendingSeq(task, snap['pending'].get('requestId')) <= after)


def _blockWait(task, after, timeout, ignorePendingRequestId=None):
    """阻塞到新决策点或回合结束；after 已覆盖的 pending 不重复立即返回。"""
    deadline = time.monotonic() + max(1, min(int(timeout or 300), 600))
    snap = _waitSnapshot(task, after, ignorePendingRequestId)
    while True:
        if snap['pending'] and not _pendingCovered(task, after, snap):
            return snap
        with store.repo.lock:
            taskStatus = task.get('status') or 'queued'
        if taskStatus in WAIT_ENDERS:
            snap['status'] = taskStatus
            return snap
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if snap['status'] in ('queued', 'running'):
                snap['status'] = 'running'
            snap['lastSeq'] = after
            return snap
        with store.repo.lock:
            store.repo.evCond.wait(remaining)
        snap = _waitSnapshot(task, after, ignorePendingRequestId)
