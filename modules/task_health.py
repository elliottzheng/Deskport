# -*- coding: utf-8 -*-
"""任务生命周期巡检（批次 L）：重启后自动续接（L3）+ 卡住的工具调用（L4）
+ 楔死会话（M1：c9335556② 投递链路）。

单 daemon 5s 一跳（bindApp 注入后自起，先例 leads_inbox.bindApp）；不
import Flask——续接委托 runner._resumeWithMessage（它自己起会话线程），
报警只写事件与收件箱。

L3：web 启动时被打成 paused 且 pausedBy='restart'（tasks_store.load 只在
这条路径设）的任务，启动 60 秒后自动发一条续接消息，每个任务只自动续一次
（发前即清标记，失败也不重试——用户主动暂停/线程猝停都不带这个标记，
构造上就不会被续）。属于主管的往收件箱写一条 notice。

L4：任务 running 且当前工具调用超过 toolStallSec 没有任何事件 → 一条
status 事件；属于主管的下属往收件箱写 failure，无主管的留一个 _toolStall
标记进指挥台「等你处理」（command_view 读它，工具收尾即清）。每次工具
调用只报一次（_currentTool.stalled 标记）。

M1：任务 running 但会话线程已卡死（prompt 永不返回）——消息只会在持久
队列里静默排队、事件流停更（主控连发 4 条全部不投递）。先 cancel 尝试
解开卡死的回合（轮末 drain 恢复投递），仍无活动判 failed 并带明确错误
（后续 message 得到 409 点名而不是静默排队）。
"""
import logging
import os
import threading
import time

import config
import modules.meta as meta
from modules import disk_hygiene, leads_inbox, task_result, task_resume_guard, task_state
from modules import tasks_runner as runner
from modules import tasks_store as store

log = logging.getLogger('task-health')
SWEEP_SEC = 5
AUTO_RESUME_DELAY_SEC = 60        # web 启动后多久才自动续（给手动续接留窗口）
WEDGE_IDLE_SEC = 900              # M1：running 且无任何事件/流水写这么久 → 疑似楔死
WEDGE_CANCEL_GRACE_SEC = 120      # M1：打断后仍无活动的宽限（秒）
_startedAt = time.time()          # 模块导入≈web 启动；测试可 monkeypatch
_started = False


def bindApp(app):
    """create_app 注入后拉起巡检线程（照 leads_inbox.bindApp；app 本身不用）。"""
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True,
                         name='task-health').start()


def _loop():
    while True:
        try:
            tick(time.time())
        except Exception as e:      # 巡检失败不能带走线程，下一跳重试
            log.warning('task health tick failed: %s', e)
        time.sleep(SWEEP_SEC)


def tick(now=None):
    """扫一跳（测试可直接调）：L3 自动续接 + L4 工具卡住报警 + M1 楔死会话。"""
    now = now if now is not None else time.time()
    _autoResume(now)
    _toolStall(now)
    _unsettledTools(now)
    _wedgedSessions(now)
    _autoArchive(now)
    _diskHygiene(now)


# ---------------------------------------------------------------- L3

# 驱动（driver.py）的「接着跑」不发消息、只重新等；这里是平台代发的续接
# 文案，口径同 COLLABORATION.md §7：中断后先查实况，别凭记忆假设上一步
AUTO_RESUME_TEXT = ('Deskport 服务重启过，本任务已自动续接。先查状态与产物'
                    '实况（别凭记忆假设上一步成败），再接着跑。')


def _autoArchive(now):
    try:
        from modules import task_archive
        task_archive.tick(now=now)
    except Exception as e:
        log.warning('auto archive hook failed: %s', e)


def _diskHygiene(now):
    try:
        tasks = {t['id']: t for t in store.repo.list() if t.get('id')}
        disk_hygiene.tick(now=now, tasks_by_id=tasks, current_build=meta.BUILD)
    except Exception as e:
        log.warning('disk hygiene hook failed: %s', e)


def _autoResume(now):
    """重启打断的任务（P0-A）：waiting 不续；真打断按闲置分级(<2h/2-24h/>24h)。"""
    if not task_resume_guard.enabled():
        return
    if now - _startedAt < AUTO_RESUME_DELAY_SEC:
        return
    store.repo.load()
    for task in store.repo.list():
        if (task.get('status') or '') != 'paused' \
                or task.get('pausedBy') != 'restart':
            continue
        with store.repo.lock:
            if task.get('pausedBy') != 'restart':     # 锁内复查：只续一次
                continue
            task['pausedBy'] = ''
            store.repo.save()
        if task.get('restartPrevStatus') == 'waiting':
            task_resume_guard.auditAutoResume(task, 'skipped', 'waiting', 0.0)
            log.info('skip auto resume (was waiting): %s', task['id'])
            continue
        if int(task.get('resultCount') or 0) > 0:   # 已交付过结果 = 等验收
            task_resume_guard.auditAutoResume(task, 'skipped', 'delivered', 0.0)
            leads_inbox.emit(task, 'notice',
                             '任务 %s 已交付，重启后不自动续接（等待验收；'
                             '需要返工请手动派活）' % task['id'][:8])
            log.info('skip auto resume (delivered): %s', task['id'])
            continue
        tier, idle_h = task_resume_guard.classify(task, now)
        if tier == 'pending':
            with store.repo.lock:
                task['resumePendingConfirm'] = True
                task['resumePendingAt'] = now
                task['resumePendingIdleHours'] = round(idle_h, 2)
                store.repo.save()
            task_resume_guard.auditAutoResume(task, 'pending', tier, idle_h)
            store.repo.append_event(
                task, 'status', source='auto-resume', originTask=task['id'],
                idleHours=round(idle_h, 2), tier=tier,
                text='任务闲置 %.1f 小时超过自动续接上限，已转待确认队列（不自动续接）' % idle_h)
            leads_inbox.emit(task, 'notice',
                             '任务 %s 闲置 %.1fh 超限，重启后未自动续接，请人工确认续接或关闭'
                             % (task['id'][:8], idle_h))
            log.info('skip auto resume (stale %.1fh -> pending): %s', idle_h, task['id'])
            continue
        isReadonly = (tier == 'readonly')
        effectiveMode = 'default' if isReadonly else (task.get('mode') or 'auto')
        guardName = 'readonly' if isReadonly else ''
        with store.repo.lock:
            task['autoResumedAt'] = now
            task['_wakeSource'] = 'auto-resume'
            if isReadonly:
                task['_resumeGuard'] = 'readonly'
                task['_resumeSkipDrain'] = True
            store.repo.save()
        if isReadonly:
            resumeText = task_resume_guard.READONLY_RESUME_TEXT
        else:
            resumeText = AUTO_RESUME_TEXT
            bounds = []
            if task.get('footprint'):
                bounds.append('只动声明过的足迹 %s' % ', '.join(
                    str(x) for x in task.get('footprint')[:4]))
            if task.get('expects'):
                bounds.append('完成后用 submit_result 提交（%s）后待命'
                              % task.get('expects'))
            if bounds:
                resumeText += '任务边界提醒：' + '；'.join(bounds) + '。'
        task_resume_guard.auditAutoResume(
            task, 'readonly' if isReadonly else 'ok', tier, idle_h,
            effectiveMode=effectiveMode, guard=guardName)
        store.repo.append_event(
            task, 'status', source='auto-resume', originTask=task['id'],
            idleHours=round(idle_h, 2), tier=tier, resumeGuard=guardName,
            text=('重启自动续接（只读汇报轮，已强制降级 default 禁写/禁 exec）'
                  if isReadonly else '重启自动续接（闲置 %.1fh）' % idle_h))
        log.info('auto resume after restart (%s, %.1fh): %s', tier, idle_h, task['id'])
        try:
            runner._resumeWithMessage(task, resumeText)
        except Exception as e:
            with store.repo.lock:
                task['_resumeGuard'] = ''
                task['_resumeSkipDrain'] = False
            log.warning('auto resume %s failed: %s', task['id'], e)
            continue
        leads_inbox.emit(task, 'notice',
                         ('任务 %s 重启后进入只读汇报轮（闲置 %.1fh），请确认后再执行修改'
                          % (task['id'][:8], idle_h)) if isReadonly
                         else ('任务 %s 因重启被打断，已自动续接' % task['id'][:8]))


# ---------------------------------------------------------------- L4

def _waitedText(sec):
    """无输出时长的文案：≥60s 说分钟，<60s 说秒（toolStallSec 可以配成
    30 这种小值，分钟数会是 0——返工：指挥台因此显示过「? 分钟」）。"""
    return '%d 分钟' % (sec // 60) if sec >= 60 else '%d 秒' % sec


def _toolStall(now):
    """running 任务里超过 toolStallSec 没有任何事件的工具调用：报警一次。"""
    sec = config.getToolStallSec()
    if sec <= 0:
        return
    store.repo.load()
    for task in store.repo.list():
        if (task.get('status') or '') != 'running':
            continue
        with store.repo.lock:
            tool = task.get('_currentTool')
            if not isinstance(tool, dict) or tool.get('stalled'):
                continue
            since = float(tool.get('since') or 0)
            if now - since < sec \
                    or now - float(task.get('lastActiveAt') or 0) < sec:
                continue
            name = str(tool.get('name') or 'tool')
            tool['stalled'] = True
            if not str(task.get('lead') or ''):
                # 无主管：留标记给指挥台「等你处理」（command_view 读它）
                task['_toolStall'] = {'name': name, 'since': since,
                                      'at': now, 'sec': sec}
            store.repo.save()
        store.repo.append_event(
            task, 'status',
            text='工具 %s 已 %s无输出（疑似卡住；要停就取消这一轮）'
                 % (name, _waitedText(sec)))
        if str(task.get('lead') or ''):
            leads_inbox.emit(task, 'failure',
                             '任务 %s 的 %s 已 %s无输出'
                             % (task['id'][:8], name, _waitedText(sec)))


def _unsettledTools(now):
    """轮末未收尾工具标记的等待态兜底（反馈 3e620007③）。

    hub 轮末写 task['_pendingTools'] 时已落 status 告警 + 主管 failure/指挥台
    标记（notified=True）；巡检只补报没有通知过的遗留标记（重启/旧数据/
    通知前崩溃），waiting 与 running 都覆盖。每个标记只报一次
    （healthAlerted），迟到结果清除标记后自然消失，不重复报警也不误伤
    正常等待任务（没有标记的 waiting 不扫）。"""
    sec = config.getToolStallSec()
    if sec <= 0:
        return
    store.repo.load()
    for task in store.repo.list():
        if (task.get('status') or '') not in ('running', 'waiting'):
            continue
        with store.repo.lock:
            marker = task.get('_pendingTools')
            if not isinstance(marker, dict) or not marker.get('tools'):
                continue
            if marker.get('notified') or marker.get('healthAlerted'):
                continue
            at = float(marker.get('at') or 0)
            if now - at < sec:
                continue
            tools = [t for t in (marker.get('tools') or []) if isinstance(t, dict)]
            if not tools:
                continue
            names = '、'.join(sorted({str(t.get('name') or 'tool')
                                      for t in tools})[:3])
            marker['healthAlerted'] = True
            marker['notified'] = True
            if not str(task.get('lead') or ''):
                task['_toolStall'] = {'name': names, 'since': at,
                                      'at': now, 'sec': sec}
            store.repo.save()
        store.repo.append_event(
            task, 'status',
            text='任务处于 %s，但仍有 %d 个工具调用未收尾（%s）'
                 % (task.get('status') or '', len(tools), names))
        if str(task.get('lead') or ''):
            leads_inbox.emit(
                task, 'failure',
                '任务 %s 仍有 %d 个工具调用未收尾（%s）'
                % (task['id'][:8], len(tools), names))


# ---------------------------------------------------------------- M1 楔死会话

def _logMtime(task):
    """任务流水文件的 mtime（epoch 秒）；assistant_chunk 只进流水不进事件，
    长文本生成不能误判成无活动。读不到返回 0。"""
    try:
        return os.path.getmtime(store.repo.log_path(task))
    except OSError:
        return 0


def _wedgedSessions(now):
    """楔死会话（M1，反馈 c9335556②）：running 但会话线程卡死（prompt 永不
    返回）——消息在持久队列里静默排队、事件流停更。活跃度看 lastActiveAt
    （事件刷新）与流水 mtime（chunk 刷新）二者最大值。

    两段处理：先 cancel 尝试解开卡死的回合（轮末 drain 会把排队消息投出去，
    消息这才算送达执行方）并记下打断时刻与事件水位线；打断后宽限内既没有
    新事件、流水也没再写 → 判 failed 并带明确错误——后续 message 得到 409
    点名，而不是继续静默排队。"""
    store.repo.load()
    for task in store.repo.list():
        if (task.get('status') or '') != 'running':
            continue
        with store.repo.lock:
            lastActive = float(task.get('lastActiveAt') or 0)
            askedAt = float(task.get('_wedgeAskedAt') or 0)
            askedSeq = int(task.get('_wedgeAskedSeq') or 0)
            seqNow = int(task.get('seq') or 0)
        if askedAt:
            if seqNow > askedSeq or max(lastActive, _logMtime(task)) > askedAt + 1:
                # 打断后有新事件/流水在写：它在恢复，清标记继续观察
                with store.repo.lock:
                    task['_wedgeAskedAt'] = 0
                    task['_wedgeAskedSeq'] = 0
                    store.repo.save()
                continue
            if now - askedAt < WEDGE_CANCEL_GRACE_SEC:
                continue          # 取消后宽限未到：等它自己收尾
            err = ('会话楔死：%d 分钟无任何活动且打断无效（prompt 未返回）。'
                   '排队消息保留在队列；稍后重试唤醒，或关闭任务重派'
                   % ((now - askedAt) // 60))
            with store.repo.lock:
                task_state.transition(task, task_state.TaskState.FAILED)
                task['endedAt'] = store._now()
                task['error'] = err
                task['_wedgeAskedAt'] = 0
                task['_wedgeAskedSeq'] = 0
                store.repo.save()
            store.repo.append_event(task, 'error', text=err)
            if str(task.get('lead') or ''):
                leads_inbox.emit(task, 'failure',
                                 '任务 %s 会话楔死（打断无效），已判失败'
                                 % task['id'][:8])
            continue
        idle = now - max(lastActive, _logMtime(task))
        if idle < WEDGE_IDLE_SEC:
            continue
        agent = store.repo.agentOf(task.get('id') or '')
        client = (agent or {}).get('client')
        if client is None:
            # 没有活客户端：正常线程退出路径会收尾；但进程猝死/defunct 时线程
            # 已经没了，任务会永远 running（反馈 53e37c0c）。宽限后直接判失败，
            # 让主管拿到明确错误而不是一直等不会再有事件的回合。
            if idle < WEDGE_IDLE_SEC + WEDGE_CANCEL_GRACE_SEC:
                continue
            err = ('执行进程失联（会话线程已退出/defunct）：%d 分钟无任何活动。'
                   '请关闭任务重派，或按 kimiSessionId 重建会话'
                   % (idle // 60))
            with store.repo.lock:
                task_state.transition(task, task_state.TaskState.FAILED)
                task['endedAt'] = store._now()
                task['error'] = err
                store.repo.save()
            store.repo.append_event(task, 'error', text=err)
            if str(task.get('lead') or ''):
                leads_inbox.emit(task, 'failure',
                                 '任务 %s 执行进程失联，已判失败'
                                 % task['id'][:8])
            continue
        store.repo.append_event(
            task, 'status',
            text='检测到会话 %d 分钟无任何活动，已尝试打断当前轮'
                 '（排队消息将在轮末恢复投递）' % (idle // 60))
        try:
            client.cancel()
        except Exception:
            pass
        with store.repo.lock:
            task['_wedgeAskedAt'] = now
            task['_wedgeAskedSeq'] = int(task.get('seq') or 0)
            store.repo.save()
