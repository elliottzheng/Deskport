# -*- coding: utf-8 -*-
"""僵尸任务自动续接护栏（P0-A）：闲置分级 + 只读硬拒 + 跨端审计。

口径（2026-12-27 拍板）：
- waiting 重启绝不打 pausedBy='restart'，永不自动续接。
- 真正被重启打断的 running/queued 任务按闲置时长分级：
    < autoResumeMaxIdleHours（默认 2h）      -> normal（正常自动续接）
    [maxIdleHours, autoResumeReadonlyHours)  -> readonly（强制 mode=default、
                                                顶层硬 deny 禁写/禁 exec/禁 submit_result、
                                                不 drain 旧队列，仅只读汇报等确认）
    >= autoResumeReadonlyHours（默认 24h）   -> pending（不自动续接，进待确认队列）
"""
import re
import time

import config
from modules import events

DEFAULT_MAX_IDLE_HOURS = 2.0
DEFAULT_READONLY_HOURS = 24.0
PURE_READ_NAMES = re.compile(r'^(read|grep|glob|ls|search|view)\b', re.I)
READONLY_DENY_TEXT = '只读续接护栏生效：本轮仅允许只读检查与汇报，已硬拒绝写操作/命令执行/交付'

READONLY_RESUME_TEXT = (
    'Deskport 服务重启过，本任务因闲置超过自动续接窗口进入【只读汇报轮】：'
    '请仅基于现有状态与只读查看，简明汇报当前进度、产物实况与下一步建议，'
    '等待人类或主管确认后再执行任何修改、构建或提交（本轮所有写文件、命令执行与提交工具已被硬拒绝）。'
)


def enabled():
    """沿用 autoResumeAfterRestart，同时兼容 autoResumeEnabled=false。"""
    if not config.getAutoResumeAfterRestart():
        return False
    return config.load().get('autoResumeEnabled', True) is not False


def maxIdleHours():
    raw = config.load().get('autoResumeMaxIdleHours', DEFAULT_MAX_IDLE_HOURS)
    try:
        val = float(raw)
        return val if val >= 0 else DEFAULT_MAX_IDLE_HOURS
    except (TypeError, ValueError):
        return DEFAULT_MAX_IDLE_HOURS


def readonlyHours():
    raw = config.load().get('autoResumeReadonlyHours', DEFAULT_READONLY_HOURS)
    try:
        val = float(raw)
        return max(val, maxIdleHours())
    except (TypeError, ValueError):
        return max(DEFAULT_READONLY_HOURS, maxIdleHours())


def idleHours(task, now=None):
    """计算任务距上次活跃的闲置小时数；缺少时间戳按超期保守处理。"""
    now = time.time() if now is None else float(now)
    last = float(task.get('lastActiveAt') or task.get('startedAt')
                 or task.get('createdAt') or 0)
    if last <= 0:
        return readonlyHours() + 1.0
    return max(0.0, (now - last) / 3600.0)


def classify(task, now=None):
    """返回 (tier, idle_h)：tier ∈ {'normal', 'readonly', 'pending'}。"""
    idle_h = idleHours(task, now)
    if idle_h < maxIdleHours():
        return 'normal', idle_h
    if idle_h < readonlyHours():
        return 'readonly', idle_h
    return 'pending', idle_h


def isReadonlyGuard(task=None, policy=None):
    """任务运行态或 policy 任一侧声明 resumeGuard=readonly 即生效。"""
    if isinstance(task, dict) and task.get('_resumeGuard') == 'readonly':
        return True
    pol = policy if isinstance(policy, dict) else (
        (task or {}).get('policy') if isinstance(task, dict) else None)
    return isinstance(pol, dict) and pol.get('resumeGuard') == 'readonly'


def evaluateReadonly(kind='', name='', cmd=''):
    """只读续接硬护栏（置于 policy 最顶部）：仅放行无 shell 命令的纯只读工具。

    任何带命令文本（exec/shell）、写工具、todowrite、submit_result 或未知工具
    一律返回硬 deny（绝不返回 ask，避免被 auto-approve 或主管自动批放行）。
    """
    if (cmd or '').strip():
        return 'deny', 'resume-guard:readonly'
    if (kind or '').lower() == 'read' or PURE_READ_NAMES.match(name or ''):
        return 'allow', 'resume-guard:readonly'
    return 'deny', 'resume-guard:readonly'


def auditAutoResume(task, result, tier, idle_h, effectiveMode='', guard='',
                    note=''):
    """写独立审计事件 agent.task.auto_resume（control_audit.jsonl）。"""
    tid = str((task or {}).get('id') or '')
    prev = str((task or {}).get('restartPrevStatus') or '')
    parts = [
        'source=auto-resume',
        'originTask=%s' % tid,
        'tier=%s' % tier,
        'idleHours=%.2f' % float(idle_h),
    ]
    if prev:
        parts.append('prevStatus=%s' % prev)
    if effectiveMode:
        parts.append('mode=%s' % effectiveMode)
    if guard:
        parts.append('resumeGuard=%s' % guard)
    if note:
        parts.append(note)
    return events.log('agent.task.auto_resume', tid, result,
                      ' '.join(parts), '')