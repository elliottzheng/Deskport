# -*- coding: utf-8 -*-
"""会话接回（批次 DR）：kimiSessionId 接手遇 "in use" 的善后。

节点侧残留进程（任务已关闭、但 node 的 kimi 还持锁）会让接手立刻失败：
"This session is in use by another Kimi Code CLI instance"——fork 副本与
直接接管都认这把锁。这里按节点已有的结束会话接口（DELETE /api/sessions）
清场后重试一次；仍有未关闭任务在用时不杀，错误里点名是谁。
"""
import logging
import time

from modules import tasks_store as store

log = logging.getLogger('session-adopt')

KILL_WAIT_SEC = 2.0      # 进程终止后等锁释放的秒数（kimi 锁随进程死亡释放）
UNCLOSED = ('closed', 'cancelled')   # 这两个状态不算占用


def holdersOf(kimiSessionId, excludeTaskId='', includeClosed=False):
    """还在占用该 kimi 会话的任务（默认 close/cancelled 不算占用）。

    excludeTaskId：接回任务自己的卡——start() 重试路径上任务卡已建，
    不排除会把自己当成占用者，永远接不回来。
    includeClosed：DR-S2 重试仍失败时点名用——节点侧进程可能没随任务
    关闭而退出，已关闭/已取消的任务也算占用者，一并列出来。
    """
    wanted = str(kimiSessionId or '').strip()
    if not wanted:
        return []
    store.repo.load()
    with store.repo.lock:
        out = []
        for t in store.repo.list():
            if t.get('id') == excludeTaskId:
                continue
            if not includeClosed and t.get('status') in UNCLOSED:
                continue
            if wanted in ((t.get('sessionId') or ''),
                          (t.get('kimiSessionId') or '')):
                out.append({'id': t.get('id') or '',
                            'title': t.get('title') or '',
                            'status': t.get('status') or '',
                            'node': t.get('node') or ''})
        return out


def _holdersError(kimiSessionId, holders, retry=None):
    """点名占用者的错误（接管前判定与清场后重试两条路径合用这一个构造）。

    retry=None：接管前就有未关闭任务在用——先关闭占用任务，或改用 fork 副本；
    retry=重试时的异常：DR-S2 清场后仍 in use——占用者含 closed/cancelled
    （节点侧进程可能没退）；一条占用记录都没有时附节点原文，不只抛原文。
    """
    who = '、'.join('%s（%s，%s）' % (h['id'], h['title'] or '无标题',
                                     h['status']) for h in holders[:3])
    if len(holders) > 3:
        who += ' 等 %d 个' % len(holders)
    if retry is None:
        return RuntimeError(
            '会话 %s 正被未关闭任务占用：%s——先关闭占用任务，或改用 fork 副本接手'
            % (kimiSessionId, who))
    if holders:
        return RuntimeError(
            '会话 %s 清场后重试仍 in use：节点侧进程未退出（占用任务：%s）——'
            '稍后重试，或先关闭这些任务' % (kimiSessionId, who))
    return RuntimeError(
        '会话 %s 清场后重试仍 in use，且没有任务占用记录（节点侧残留进程，'
        '原文：%s）——稍后重试' % (kimiSessionId, retry))


def ensureSessionFree(nodeName, kimiSessionId, excludeTaskId='', waitSec=None):
    """接回前清场：有未关闭任务在用 → 抛错（不强杀）；没有 → 经节点结束该
    会话的残留进程，等锁释放后返回，供调用方重试。"""
    holders = holdersOf(kimiSessionId, excludeTaskId)
    if holders:
        raise _holdersError(kimiSessionId, holders)
    from modules.agent_nodes import shutdownNodeSession
    shutdownNodeSession(nodeName or 'local', kimiSessionId)
    if waitSec is None:
        waitSec = KILL_WAIT_SEC
    if waitSec > 0:
        time.sleep(waitSec)


def clearOrphanTurn(client, task):
    """续接前清掉节点上的孤儿回合（2026-11-30 反馈 25ce93fe）。

    hub 重启/会话线程猝死后，节点侧重启前那个 turn 还在跑——它可能永久
    卡在等一个随旧 hub 一起死掉的审批决策。续接会话 attach 上去就是
    「节点上一轮仍在执行」，一路等到「节点会话持续忙」失败（今天多次，
    213–882 秒）。续接 = hub 侧没有在飞回合——节点上还跑着的 turn 定义
    上就是孤儿：先杀再接，别让新会话撞一个永远不会停的旧回合。kimi 会话
    在磁盘上持久，杀掉进程锁后 session/load 照常回放历史，不丢产出。

    匹配两个 id：sessionId（当前活着的会话）与 kimiSessionId（续接目标）。
    fork 接回后两者不同——kimiSessionId 是原始会话，节点上跑的却是 fork
    副本；只按 kimiSessionId 找会永远匹配不到活的那个（反馈 a50d0200：
    F2 重启续接后钩子没生效，就是因为这个）。
    """
    node = str(getattr(client, 'node_name', '') or '').strip()
    kids = []
    for key in ('sessionId', 'kimiSessionId'):
        val = str(task.get(key) or '').strip()
        if val and val not in kids:
            kids.append(val)
    if not node or not kids:
        return                      # 本机 stdio / 没有既有会话：无从谈起
    from modules import agent_nodes
    entry = agent_nodes.findNode(node)
    if entry is None:
        return
    try:
        status, data = agent_nodes.nodeRequest(entry, 'GET', '/api/sessions',
                                               timeout=10)
    except Exception as e:
        log.info('clearOrphanTurn %s: 问不到节点 %s（%s），跳过',
                 task.get('id'), node, str(e)[:80])
        return                      # 问不到节点：不挡续接，startSession 自己会报
    if status != 200 or not isinstance(data, dict):
        log.info('clearOrphanTurn %s: 节点 %s 列表异常（%s），跳过',
                 task.get('id'), node, status)
        return
    for item in data.get('sessions') or []:
        if not isinstance(item, dict) or item.get('kimiSessionId') not in kids:
            continue
        if item.get('running') and not item.get('dead'):
            log.info('clearOrphanTurn %s: 节点会话 %s 回合在跑，杀'
                     % (task.get('id'), str(item.get('kimiSessionId'))[:24]))
            agent_nodes.shutdownNodeSession(node, item.get('kimiSessionId'))
        else:
            log.info('clearOrphanTurn %s: 节点会话 %s 未在跑（running=%s），'
                     '不杀' % (task.get('id'),
                               str(item.get('kimiSessionId'))[:24],
                               item.get('running')))
        return
    log.info('clearOrphanTurn %s: 节点 %s 列表里没有 %s 的会话',
             task.get('id'), node, kids)


def startSession(client, task):
    """会话线程的 client.start() 包装：遇节点 "in use"（残留持锁进程）→
    按未关闭占用判定清场（经节点结束会话）后重试一次；仍失败 → 抛错点名
    占用者（DR-S2：含已关闭/已取消，节点进程可能没退）。
    非接回场景（无 kimiSessionId）原样放行。"""
    try:
        return client.start(session_id=task.get('sessionId') or None)
    except Exception as e:
        text = str(e)
        # 'in use' 两种来路：kimi 侧持锁（原文 in use）与节点拒绝接管回合
        # 在跑的会话（2026-11-30 反馈 e370809f，节点侧新加的守卫）
        if 'in use' in text and getattr(client, 'kimi_session_id', ''):
            # 杀的目标用本次续接的 sessionId（节点复用分支就是按它找到那个
            # busy worker 的）；fork 接回后 client.kimi_session_id 是原始会话，
            # 按它杀会落空（反馈 a50d0200 同款错位）
            target = str(task.get('sessionId') or '') \
                or getattr(client, 'kimi_session_id', '')
            ensureSessionFree(task.get('node') or 'local', target,
                              excludeTaskId=task.get('id') or '')
            try:
                return client.start(session_id=task.get('sessionId') or None)
            except Exception as retry:
                if 'in use' not in str(retry):
                    raise
                raise _holdersError(
                    target,
                    holdersOf(target, task.get('id') or '',
                              includeClosed=True),
                    retry)
        # 会话被僵尸锁占用：直接 load 超时。续接场景改用 fork 当前会话副本
        # （换一把锁，保留当前工作；首次接手已经 fork 过，不重复）——反馈
        # fea5a8fb/db1a1f25：主管侧没有 fork 选项，只能干等 60s。
        if '会话加载超时' in text and '占用' in text \
                and task.get('sessionId') and getattr(client, 'node_name', ''):
            source = str(task.get('sessionId') or '')
            log.info('startSession 会话被占用，fork 当前会话接手: %s', source[:20])
            client.kimi_session_id = source
            client.fork = True
            return client.start(session_id=None)
        raise
