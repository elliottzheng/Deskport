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
    活没交报告"）。empty/silent 只看本轮窗口（seq0 之后）的事件——不再看
    跨轮残留 lastText（反馈 3e620007③：任务说过话后 0 工具 0 文本的轮次曾
    被误判非空，既不唤醒也不报楔死）。finalLen 给主管收件箱的轮末汇报用。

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
        empty = tools == 0 and not said
        task['lastTurn'] = {'tools': tools, 'finalLen': len(final),
                            'empty': empty,
                            'silent': tools > 0 and not said,
                            'stopReason': stopReason, 'at': store._now()}
        interrupted = stopReason in ('cancelled', 'error')
        if not interrupted:
            if empty:
                task['_emptyStreak'] = emptyStreak(task) + 1
            else:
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


def pendingTools(task, seq0):
    """本轮窗口（seq>seq0）里未匹配 tool_result 的 tool 调用（反馈 3e620007③）。

    按 callId 配对：tool 事件 status 已是 completed/failed 视为已收尾；
    tool_result 到达（含先到/乱序）即关闭对应 callId，后续迟到/重复的
    pending 不再反算。没有 callId 的旧形态事件不参与（无法配对，宁可不误报）。
    返回 [{'callId','name'}]，保持首次出现顺序。
    """
    with store.repo.lock:
        evs = [e for e in task.get('events') or [] if int(e.get('seq') or 0) > seq0]
    openCalls = {}
    closed = set()
    for event in evs:
        cid = str(event.get('callId') or '')
        if not cid:
            continue
        etype = event.get('type')
        if etype == 'tool':
            status = str(event.get('status') or '')
            # 只认明确的 pending/in_progress：缺 status 的旧形态/测试桩
            # 不参与（无法区分正常收尾与未收尾，宁可不误报）
            if status not in ('pending', 'in_progress') or cid in closed:
                continue
            openCalls.setdefault(cid, {'callId': cid,
                                       'name': event.get('name') or 'tool'})
        elif etype == 'tool_result':
            closed.add(cid)
            openCalls.pop(cid, None)
    return list(openCalls.values())


def recordPendingTools(task, seq0, reported=None):
    """轮末未收尾工具落标记/告警（反馈 3e620007③）。

    合并两路来源：节点 turn_end 上报的 pendingTools + hub 本轮事件窗口扫描
    （pendingTools）。新发现（此前未标记）的工具并入 task['_pendingTools']
    {'tools':[{callId,name}], 'at', 'lastAt', 'turnSeq0', 'notified',
    'healthAlerted'}，并落一条 status 告警事件；有 lead 时向主管收件箱写
    failure，无 lead 时由指挥台读这个标记（command_view kind=stall）。
    迟到 tool_result 经 settlePendingTool 清除对应项，清空即删标记。
    返回当前全部仍未收尾的列表。"""
    reported = reported if isinstance(reported, list) else []
    found = []
    seenFind = set()
    for item in list(reported) + pendingTools(task, seq0):
        if not isinstance(item, dict):
            continue
        cid = str(item.get('callId') or '')
        name = str(item.get('name') or 'tool')
        key = cid or name
        if key in seenFind:
            continue
        seenFind.add(key)
        found.append({'callId': cid, 'name': name})
    if not found:
        return []
    with store.repo.lock:
        prev = task.get('_pendingTools')
        prev = prev if isinstance(prev, dict) else {}
        tools = [t for t in (prev.get('tools') or []) if isinstance(t, dict)]
        seen = {str(t.get('callId') or '') or str(t.get('name') or '')
                for t in tools}
        added = []
        for item in found:
            key = item['callId'] or item['name']
            if key in seen:
                continue
            seen.add(key)
            entry = {'callId': item['callId'], 'name': item['name']}
            tools.append(entry)
            added.append(entry)
        if not added:
            return tools
        now = store._now()
        marker = {'tools': tools, 'at': prev.get('at') or now,
                  'lastAt': now, 'turnSeq0': seq0,
                  'notified': bool(prev.get('notified')),
                  'healthAlerted': bool(prev.get('healthAlerted'))}
        task['_pendingTools'] = marker
        store.repo.touch()
    names = '、'.join(sorted({t['name'] for t in added})[:3])
    store.repo.append_event(
        task, 'status',
        text='本轮结束时仍有 %d 个工具调用未收尾（%s）：会话已返回但工具结果'
             '未到；后续消息可能空转重复，迟到结果到达会自动清除标记'
             % (len(added), names))
    with store.repo.lock:
        marker = task.get('_pendingTools')
        if isinstance(marker, dict):
            marker['notified'] = True
            store.repo.touch()
    if not task.get('closedByUser'):
        if str(task.get('lead') or ''):
            leads_inbox.emit(
                task, 'failure',
                '任务 %s 本轮结束时工具 %s 仍未收尾（结果未到），后续消息可能'
                '空转重复；请检查或关闭重派' % (task['id'][:8], names))
    return tools


def settlePendingTool(task, callId=''):
    """迟到 tool_result 收尾：从 task['_pendingTools'] 移除对应调用，清空即
    删标记并落一条 status（反馈 3e620007③）。callId 缺失时移除最早一项。
    返回是否真的清掉了标记项。"""
    cid = str(callId or '')
    with store.repo.lock:
        marker = task.get('_pendingTools')
        if not isinstance(marker, dict):
            return False
        tools = [t for t in (marker.get('tools') or []) if isinstance(t, dict)]
        before = len(tools)
        if cid:
            tools = [t for t in tools
                     if str(t.get('callId') or '') != cid]
        elif tools:
            tools = tools[1:]
        if len(tools) == before:
            return False
        if tools:
            marker['tools'] = tools
        else:
            task['_pendingTools'] = None
        store.repo.touch()
    store.repo.append_event(
        task, 'status',
        text='未收尾工具的迟到结果到达，已收尾并清除未收尾标记')
    return True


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
