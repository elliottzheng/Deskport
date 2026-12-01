# -*- coding: utf-8 -*-
"""轮次形态判定与空轮唤醒（M1：反馈 a08ae6be / c9335556① / 752734fa）。

从 tasks_runner 拆出（存量只减不增）：_markTurnKind 的 lastTurn 判定 +
轮末善后（expects 追问）搬来这里，外加空轮自动唤醒——

  * 连续 EMPTY_TURN_THRESHOLD 次空轮（0 工具 0 文本就结束）不直接收工，
    自动补一发固定文案的唤醒 prompt（事件流可见）；
  * 唤醒 EMPTY_TURN_MAX_WAKE 次仍空轮 → 判楔死：status 事件 + 主管收件箱
    failure，交回等待态让人决定（关闭重派 / fork 接手）；
  * 空轮计数随非空轮清零，唤醒次数同理。

行为全部事件可见（status / 收件箱），不静默。阈值是本模块常量，不进
config.json（规格：配置项用模块常量即可）。
"""
from modules import leads_inbox, task_result
from modules import tasks_store as store

# 连续这么多次空轮才自动唤醒（规格 N=2）
EMPTY_TURN_THRESHOLD = 2
# 自动唤醒次数上限：用满仍空轮 → 判楔死并上报
EMPTY_TURN_MAX_WAKE = 2
# 唤醒 prompt（固定文案，可配置常量）
EMPTY_WAKE_TEXT = ('上一轮没有任何输出就结束了（空轮：0 工具 0 文本）。请继续'
                   '推进任务：要么调用工具干活，要么用一句话说明当前结论或阻塞'
                   '点；不要空手结束轮次。')


def emptyStreak(task):
    """连续空轮计数（内存态，会话线程独占；M2 的活性摘要读它）。"""
    return int(task.get('_emptyStreak') or 0)


def markTurn(task, seq0, stopReason=''):
    """本轮形态（2026-11-13 早夭事件 + 2026-11-14 事件二/P1-4 反馈）：empty =
    0 工具 0 文本就结束（反复空转）；silent = 调了工具却一句终稿都没落（"干完
    活没交报告"）。text 看本轮窗口内的 assistant 事件——chunk 在流但没 flush
    出来对调用方就是没有终稿（lastText 跨轮残留，不能用）。finalLen 给主管
    收件箱的轮末汇报用（批次 P3：有终稿才报字数）。

    同时维护空轮计数（M1）：自然结束的空轮 +1，非空轮连同唤醒次数一起清零；
    被打断/出错的轮（stopReason=cancelled/error）不说明模型不响应，计数原样
    不动——它既不加分，也不清零。
    """
    with store.repo.lock:
        evs = [e for e in task.get('events') or [] if int(e.get('seq') or 0) > seq0]
        tools = sum(1 for e in evs if e.get('type') == 'tool')
        said = any(e.get('type') == 'assistant' and (e.get('text') or '').strip() for e in evs)
        final = next((e.get('text') or '' for e in reversed(evs)
                      if e.get('type') == 'assistant'), '')
        task['lastTurn'] = {'tools': tools, 'finalLen': len(final),
                            'empty': tools == 0 and not said
                            and not (task.get('lastText') or '').strip(),
                            'silent': tools > 0 and not said,
                            'stopReason': stopReason, 'at': store._now()}
        interrupted = stopReason in ('cancelled', 'error')
        if task['lastTurn']['empty'] and not interrupted:
            task['_emptyStreak'] = emptyStreak(task) + 1
        elif not task['lastTurn']['empty']:
            task['_emptyStreak'] = 0
            task['_emptyWakes'] = 0
            task['_emptyWedged'] = False
        store.repo.touch()   # 批 PS2：非关键字段等 1 秒 flush（轮末的
        # WAITING 变迁 save 会把它一起带走，见 _promptOnce）
    # 批次 P3 触发点（2026-11-14）：空转/静默轮 → 主管收件箱 failure
    if not task.get('closedByUser') and (task['lastTurn']['empty']
                                          or task['lastTurn']['silent']):
        leads_inbox.emit(task, 'failure', '任务 %s 上一轮%s'
                         % (task['id'][:8],
                            '空转（0 工具 0 文本）' if task['lastTurn']['empty']
                            else '静默（有工具无终稿）'))


def followUp(task, client, reprompt):
    """轮末善后（_promptOnce 轮末调用）：expects=impl 的任务走批 G1 结果
    追问（结果型任务的提醒归 G1 专属，M1 不再叠加——否则审批放行后交付
    等待期会被空轮唤醒多插一轮，反馈 wi-207a17 集成实测）；无 expects 的
    任务才用 M1 空轮唤醒兜楔死。任一路真的又开了一轮，由调用方补
    「这轮结束，等你继续」。"""
    empty = bool((task.get('lastTurn') or {}).get('empty'))
    if empty:
        # 0 工具 0 文本是异常轮次：优先走空轮重试，不消耗 submit_result
        # 追发次数（反馈 4754f80a：验收空转两次直接落 result_missing）。
        reason = (task.get('lastTurn') or {}).get('stopReason') or ''
        store.repo.append_event(
            task, 'status',
            text='检测到空轮（0 工具 0 文本%s），不计结果追发次数'
                 % (', stopReason=%s' % reason if reason else ''))
        return _recoverEmptyTurn(task, client, reprompt)
    if not task.get('expects'):
        return False
    nudge = task_result.nudgeText(task)
    if nudge:
        store.repo.append_event(task, 'user', text=nudge,
                                by=task_result.NUDGE_BY)
        return bool(reprompt(task, client, nudge))
    task_result.noteMissing(task)
    return False


def _recoverEmptyTurn(task, client, reprompt):
    """连续空轮自动唤醒（M1）。返回 True = 已代发唤醒 prompt（调用方据此补
    轮末状态事件）；False = 没触发（含楔死已上报的情形）。"""
    streak = emptyStreak(task)
    if streak < EMPTY_TURN_THRESHOLD:
        return False
    wakes = int(task.get('_emptyWakes') or 0)
    if wakes >= EMPTY_TURN_MAX_WAKE:
        if not task.get('_emptyWedged'):
            task['_emptyWedged'] = True
            store.repo.append_event(
                task, 'status',
                text='检测到连续 %d 次空轮、自动唤醒 %d 次均无效，判定会话楔死：'
                     '请关闭任务重派，或用 kimiSessionId+fork 接手会话'
                     % (streak, wakes))
            leads_inbox.emit(
                task, 'failure',
                '任务 %s 连续 %d 次空轮，自动唤醒 %d 次无效（楔死）：关闭重派或'
                ' fork 接手' % (task['id'][:8], streak, wakes))
        return False
    task['_emptyWakes'] = wakes + 1
    store.repo.append_event(
        task, 'status',
        text='检测到空轮（连续 %d 次无工具无输出），已自动唤醒（第 %d/%d 次）'
        % (streak, wakes + 1, EMPTY_TURN_MAX_WAKE))
    reprompt(task, client, EMPTY_WAKE_TEXT)
    return True
