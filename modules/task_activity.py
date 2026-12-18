# -*- coding: utf-8 -*-
"""任务活性可观测（M2：反馈 6a08eddc / M4 任务卡字段 / M5 内存提示）。

/wait 原来只回 events/tools 计数，主控要拉全量 events 自己解析才知道执行方
在干什么；数据源都在 runner 内存里（_currentTool/lastText/事件 at/空轮计数），
只是没进响应。本模块把两处读口合一：

  * snapshot(task)   → /wait 响应的 activity 字段；
  * cardExtras(task) → GET /api/tasks/<id> 的可观测字段（tasks_store 摘要
    只减不增，新字段在这里挂上去）。
"""
from modules import task_admission, task_bg_procs


def snapshot(task):
    """/wait 的活性摘要（M2）：{currentTool, lastText≤200, lastEventAt,
    空轮计数, memoryMB}。lastEventAt 是内存窗口里最后一条事件的时间戳
    （epoch 秒）；空轮计数来自 task_turn_guard（连续 0 工具 0 文本的轮数，
    函数内延迟导入——task_turn_guard → leads_inbox → task_wait → 本模块，
    模块级 import 成环）。"""
    from modules import task_turn_guard
    lastEventAt = 0
    for event in task.get('events') or []:
        at = event.get('at') or 0
        if at > lastEventAt:
            lastEventAt = at
    tool = task.get('_currentTool') or None
    return {'currentTool': (tool or {}).get('name') or None,
            'currentToolSince': (tool or {}).get('since') or None,
            'lastText': (task.get('lastText') or '')[:200],
            'lastEventAt': lastEventAt,
            'emptyTurns': task_turn_guard.emptyStreak(task),
            'memoryMB': task_admission.availableMB()}


def cardExtras(task):
    """任务卡可观测字段：当前工具、排队消息数、后台进程计数（M4）、可用
    内存（M5）。tasks_store 的 summary/summaryBrief 是只减不增的存量，新
    字段一律在这里挂到 API 响应上。"""
    marker = task.get('_pendingTools')
    pendingTools = list(marker.get('tools') or []) \
        if isinstance(marker, dict) else None
    return {'currentTool': task.get('_currentTool') or None,
            'queuedMessages': len(task.get('messageQueue') or []),
            'backgroundProcs': task_bg_procs.backgroundProcs(task),
            'pendingTools': pendingTools,
            'memoryMB': task_admission.availableMB()}
