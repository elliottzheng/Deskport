# -*- coding: utf-8 -*-
"""工作项会话复用：显式来源解析、兼容校验、候选建议与历史回显。

复用永远是显式选择：创建工作项时可传 implSessionFrom/verifySessionFrom，
平台只负责推荐候选。实际接手默认 fork；来源不可用或不兼容时回落新会话，
并在工作项 history 与 session source 字段里写清结果。
"""
import time

from modules import tasks_store as store
from modules import workitem_projects, workitem_state, workitem_store

KINDS = ('impl', 'verify')
ACTIVE_TASK_STATES = {'queued', 'running', 'waiting', 'resuming'}
SOURCE_REASON = '已集成，会话可用'


def _taskFor(wi, kind):
    if kind == 'impl':
        return store.repo.get(wi.get('implTask') or '')
    ids = list(wi.get('verifyTasks') or [])
    return store.repo.get(ids[-1]) if ids else None


def _kimiId(task):
    return str((task or {}).get('kimiSessionId') or '').strip()


def _model(task):
    return str((task or {}).get('modelEffective')
               or (task or {}).get('model') or '').strip()


def _compatReason(task, model, effort):
    srcModel = _model(task)
    if model and srcModel and model != srcModel:
        return '来源任务模型 %s 与目标模型 %s 不同' % (srcModel, model)
    srcEffort = str((task or {}).get('effort') or '').strip()
    if effort and srcEffort and effort != srcEffort:
        return '来源任务 effort=%s 与目标 effort=%s 不同' % (srcEffort, effort)
    return ''


def _newSource(reason):
    return {'mode': 'new', 'reason': reason or '未指定来源'}


def resolve(wi, kind):
    """解析显式来源；返回含 kimiSessionId 的内部结果，不可用时 mode=new。"""
    if kind not in KINDS:
        raise ValueError('kind 必须是 impl / verify')
    sourceId = str(wi.get('%sSessionFrom' % kind) or '').strip()
    if not sourceId:
        return None
    source = workitem_store.repo.get(sourceId)
    if source is None:
        return _newSource('来源工作项不存在：%s' % sourceId)
    if source.get('projectId') != wi.get('projectId'):
        return _newSource('来源工作项不属于当前项目')
    srcProject = workitem_projects.repo.get(source.get('projectId') or '') or {}
    dstProject = workitem_projects.repo.get(wi.get('projectId') or '') or {}
    if (srcProject.get('node') or 'local') != (dstProject.get('node') or 'local'):
        return _newSource('来源工作项与目标工作项执行点不同')
    if source.get('lead') and wi.get('lead') \
            and source.get('lead') != wi.get('lead'):
        return _newSource('来源工作项属于其他主管')
    if source.get('state') != workitem_state.INTEGRATED:
        return _newSource('来源工作项尚未集成（当前 %s）'
                          % (source.get('state') or '未知'))
    task = _taskFor(source, kind)
    kimiId = _kimiId(task)
    if task is None or not kimiId:
        return _newSource('来源工作项没有可复用的%s会话' % ('实施' if kind == 'impl' else '验收'))
    if task.get('status') in ACTIVE_TASK_STATES:
        return _newSource('来源会话仍活跃（%s）' % (task.get('status') or '未知'))
    reason = _compatReason(task, wi.get('%sModel' % kind) or '',
                           wi.get('%sEffort' % kind) or '')
    if reason:
        return _newSource(reason)
    return {
        'mode': 'fork', 'workItemId': sourceId, 'taskId': task.get('id') or '',
        'kimiSessionId': kimiId, 'model': _model(task),
        'effort': task.get('effort') or '', 'reason': SOURCE_REASON,
    }


def suggest(projectId, kind, lead='', model='', effort='', limit=5):
    """返回同项目/同主管的最近可用来源；只推荐，不自动复用。"""
    if kind not in KINDS:
        raise ValueError('kind 必须是 impl / verify')
    project = workitem_projects.repo.get(projectId)
    if project is None:
        return []
    try:
        limit = max(1, min(int(limit or 5), 10))
    except (TypeError, ValueError):
        limit = 5
    out = []
    for source in workitem_store.repo.list():
        if source.get('projectId') != projectId:
            continue
        if lead and source.get('lead') != lead:
            continue
        if source.get('state') != workitem_state.INTEGRATED:
            continue
        task = _taskFor(source, kind)
        if task is None or not _kimiId(task):
            continue
        if task.get('status') in ACTIVE_TASK_STATES:
            continue
        if _compatReason(task, model, effort):
            continue
        out.append({
            'workItemId': source.get('id') or '',
            'title': source.get('title') or '',
            'taskId': task.get('id') or '',
            'model': _model(task), 'effort': task.get('effort') or '',
            'mode': 'fork', 'reason': SOURCE_REASON,
            'integratedAt': (source.get('history') or [{}])[-1].get('at')
                            if source.get('history') else source.get('updatedAt') or 0,
        })
    out.sort(key=lambda x: -(x.get('integratedAt') or 0))
    return out[:limit]


def record(wi, kind, resolution, mode='', reason=''):
    """回显实际来源并写 history；不暴露原始 kimiSessionId。"""
    if kind not in KINDS:
        raise ValueError('kind 必须是 impl / verify')
    resolution = resolution or _newSource('未指定来源')
    actual = mode or resolution.get('mode') or 'new'
    why = reason or resolution.get('reason') or ''
    source = {
        'workItemId': resolution.get('workItemId') or '',
        'taskId': resolution.get('taskId') or '',
        'mode': actual, 'reason': why,
    }
    wi['%sSessionSource' % kind] = source
    entry = {
        'at': time.time(), 'from': wi.get('state') or '',
        'to': wi.get('state') or '', 'event': 'session_reuse',
        'kind': kind, 'mode': actual,
        'reason': '%s会话复用：%s%s' % (
            '实施' if kind == 'impl' else '验收', actual,
            ('；%s' % why) if why else ''),
    }
    if source['workItemId']:
        entry['sourceWorkItem'] = source['workItemId']
    if source['taskId']:
        entry['sourceTask'] = source['taskId']
    history = wi.setdefault('history', [])
    history.append(entry)
    if len(history) > workitem_state.HISTORY_MAX:
        del history[:len(history) - workitem_state.HISTORY_MAX]
