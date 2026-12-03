# -*- coding: utf-8 -*-
"""流水线巡检与集成回调（批次 G2）：tick 分派、集成作业回收入口、
集成后通知。异常检测（起不来/卡死/提前收工/换手）在 workitem_watch，
它调本模块的 tick 与 actions 的公开面。

集成回调 integrationDone 是作业线程与巡检共享的单一写者：整段在
core._lock 里读改写，杜绝"作业线程刚提交合并、巡检同时判返工"的竞态。
"""
import logging
import time

from modules import tasks_api, workitem_git, workitem_integrate
from modules import workitem_prompts, workitem_state, workitem_store
from modules import workitem_core as core
from modules import workitem_actions, workitem_flow, workitem_setup

log = logging.getLogger('workitem-pipeline')


def tick():
    """扫一遍所有未终态工作项（watch 每 2s 调；测试可直接调）。"""
    for wi in workitem_store.repo.list():
        try:
            with core._lock:
                _tickOne(wi)
        except Exception as e:      # 一个工作项炸了不能带走整条流水线
            log.warning('workitem tick failed %s: %s', wi.get('id'), e)


def _tickOne(wi):
    """单工作项一拍。整拍在项目的执行点上下文里跑：本机项目走本地 git，
    远端项目（node=ai-xmyz 等）经 SSH，调用方不必各自处理。"""
    project = core._project(wi) or {}
    with workitem_git.useNode(project.get('node')):
        return _tickOneBody(wi)


def _tickOneBody(wi):
    state = wi.get('state') or ''
    if state in (workitem_state.INTEGRATED, workitem_state.FAILED,
                 workitem_state.CANCELLED):
        return
    if state == workitem_state.QUEUED:
        workitem_setup._schedule(wi)
    elif state == workitem_state.IMPLEMENTING:
        _implTick(wi)
    elif state == workitem_state.VERIFYING:
        _verifyTick(wi)
    elif state == workitem_state.INTEGRATING:
        _integratingTick(wi)
    # needs_judgment：等主管


def _integratingTick(wi):
    """集成阶段冒出的实施任务（同步冲突返工 / continue 接回）交付了结果：
    回 implementing，让正常流水线消费（processImplResult → 验收 → 再集成）。

    旧行为没人消费：工作项干停在 integrating、lastImplCommit 不更新、
    不重新集成、decide 全 409——主管只能干等（反馈 3bf99b22：wi-bf9f4d
    冲突已解决 40 分钟无进展）。只认本阶段新派的任务（integrateImplTask），
    结果没被消化过才动，消化过的不回头（无循环）。
    """
    tid = wi.get('integrateImplTask') or ''
    if not tid:
        return                  # 本阶段没派过任务：集成作业线程驱动
    task = core.taskOf(tid)
    if task is None or not task.get('result'):
        return
    if core._resultCount(task) <= core._seen(wi, task):
        return                  # 已消化过：不重复回跳
    err = workitem_state.transition(wi, workitem_state.IMPLEMENTING,
                                    '集成阶段冲突已解决，回到实施流',
                                    task=tid)
    if not err:
        core._save(wi)


def _implTick(wi):
    task = core._implTask(wi)
    if task is None:
        core._toJudgment(wi, '实施任务 %s 不见了（可能被手工删除），请主管判断'
                         % (wi.get('implTask') or '')[:8])
        return
    if task.get('result') and core._resultCount(task) > core._seen(wi, task):
        workitem_flow.processImplResult(wi, task)
        return
    if core._ended(task):
        # 已结束且结果早已处理过（或从没有过结果）：watch 的
        # _endedWithoutResult 见「有结果」就退回这里，两边互相 defer 会把
        # 工作项永久卡在 implementing——主管既不能代交（任务已结束 409）
        # 也不能决策（implementing 不需要判断 409），无路可走
        # （2026-11-30 反馈 bdad9a5c：wi-12c9cd）。没结果的仍交 watch
        # 走接回/重试，这里只收「有结果但已处理过」的死锁情形。
        if task.get('result') \
                and core._resultCount(task) <= core._seen(wi, task):
            core._toJudgment(wi, '实施任务已%s（%s）且结果已处理过，请主管判断'
                             % (task.get('status') or '结束',
                                (task.get('error') or '')[:80]))
        return
    if task.get('status') == 'waiting' and task.get('resultNudged') \
            and not task.get('result'):
        core._toJudgment(wi, '实施方被追发一次后仍未提交结构化结果（任务 %s）'
                         % task['id'][:8])


def _verifyTick(wi):
    task = core._verifyTask(wi)
    if task is None:
        core._toJudgment(wi, '验收任务不见了（可能被手工删除），请主管判断')
        return
    pending = wi.get('verifyPending') or {}
    if pending.get('taskId') == task.get('id'):
        if task.get('status') in ('running', 'queued'):
            return              # 等当前轮结束；旧结论先不消费
        wi.pop('verifyPending', None)
        if pending.get('extra'):
            workitem_setup._ensureVerify(wi, core._project(wi),
                                         pending.get('target') or '',
                                         pending.get('base') or '',
                                         pending.get('extra') or '')
        else:
            workitem_setup._ensureVerify(wi, core._project(wi),
                                         pending.get('target') or '',
                                         pending.get('base') or '')
        core._save(wi)
        return
    if task.get('result') and core._resultCount(task) > core._seen(wi, task):
        workitem_flow.processVerdict(wi, task)
        return
    if core._ended(task):
        # 同 _implTick：验收任务已结束且结论已处理过 → 交主管判断，
        # 不留在 verifying 里和 watch 互相 defer（反馈 bdad9a5c 同族）
        if task.get('result') \
                and core._resultCount(task) <= core._seen(wi, task):
            core._toJudgment(wi, '验收任务已%s（%s）且结论已处理过，请主管判断'
                             % (task.get('status') or '结束',
                                (task.get('error') or '')[:80]))
        return
    if task.get('status') == 'waiting' and task.get('resultNudged') \
            and not task.get('result'):
        draft = core.lastAssistantText(task)
        if draft:
            wi['verifyDraft'] = {'taskId': task.get('id') or '',
                                 'text': draft, 'at': time.time()}
        core._toJudgment(wi, '验收方被追发一次后仍未提交结论（任务 %s）%s'
                         % (task['id'][:8],
                            '；已附最后自由文本作为验收草稿' if draft else ''))


# ---------------------------------------------------------------- 集成回调

def _failureSummary(step, out):
    """从门禁/测试输出里提取主管能直接读的失败摘要。"""
    lines = [str(line).rstrip() for line in str(out or '').splitlines()]
    if step == 'gates':
        for i, line in enumerate(lines):
            if '失败项' in line:
                return '\n'.join(lines[i:i + 20])[-2000:]
    marked = [line for line in lines
              if any(mark in line for mark in ('✗', 'FAILED', 'FAIL:', 'ERROR', '失败'))]
    if marked:
        return '\n'.join(marked[-20:])[-2000:]
    return '\n'.join(lines[-20:])[-2000:]


def _integrationStatus(outcome, step):
    """返回 (gates, tests)，失败前阶段用 not-run，超时用 timeout。"""
    if outcome == 'ok':
        return 'pass', 'pass'
    if outcome == 'timeout':
        return ('timeout', 'not-run') if step == 'gates' else ('not-run', 'timeout')
    if outcome == 'rework' and step == 'gates':
        return 'fail', 'not-run'
    if outcome == 'rework' and step == 'tests':
        return 'pass', 'fail'
    return 'not-run', 'not-run'


def integrationDone(wid, outcome, detail):
    """集成作业线程回call（单一写者：整段在 _lock 里读改写）。"""
    with core._lock:
        wi = workitem_store.repo.get(wid)
        if wi is None or (wi.get('state') or '') != workitem_state.INTEGRATING:
            return                  # 已被取消/主管改判
        project = core._project(wi)
        wi['integration']['log'] = workitem_store.logPath(wid)
        detailDict = detail if isinstance(detail, dict) else {}
        step = str(detailDict.get('step') or ('sync' if outcome == 'sync' else outcome))
        out = detailDict.get('out') or ('' if isinstance(detail, dict) else str(detail or ''))
        gates, tests = _integrationStatus(outcome, step)
        wi['integration']['gates'] = gates
        wi['integration']['tests'] = tests
        if outcome == 'ok':
            wi['integration']['commit'] = detail or ''
            wi['integration'].pop('failedCommit', None)
            wi['integration'].pop('failureStep', None)
            wi['integration'].pop('failureSummary', None)
            # 先收尾再进终态：integrated 就意味着任务已关、worktree 已拆
            _closeOutSafe(wi)
            err = workitem_state.transition(wi, workitem_state.INTEGRATED,
                                            '集成完成：合并提交',
                                            commit=detail)
            core._save(wi)
            if not err:
                _notifyIntegrated(wi, detail or '')
            return
        wi['integration']['failedCommit'] = wi.get('lastImplCommit') or ''
        wi['integration']['failureStep'] = step
        wi['integration']['failureSummary'] = _failureSummary(step, out)
        if outcome == 'sync':
            # §2b：集成时 main 又动了 → 回"同步"，不是直接返工
            try:
                ok, out = workitem_git.mergeMain(
                    wi.get('worktree') or '',
                    project.get('mainBranch') or 'main')
            except workitem_git.GitError as e:
                ok, out = False, str(e)
            if ok:
                workitem_integrate.start(wid, project, wi.get('branch') or '',
                                         integrationDone)
                return
            wi['syncRetries'] = int(wi.get('syncRetries') or 0) + 1
            if wi['syncRetries'] > core.SYNC_RETRY_CAP:
                core._toJudgment(wi, '同步 main 连续 %d 次冲突，请主管判断'
                                 % wi['syncRetries'])
                return
            if not core._beginAttempt(wi):
                core._toJudgment(wi, '同步冲突且返工次数已达上限')
                return
            err = workitem_state.transition(wi, workitem_state.IMPLEMENTING,
                                            '集成冲突→同步仍冲突，返工',
                                            task=wi.get('implTask') or '')
            core._save(wi)
            if not err:
                workitem_actions.sendToImpl(
                    wi, workitem_prompts.syncConflictMessage(
                        wi.get('footprintActual') or wi.get('footprint') or [],
                        out), '同步冲突')
            return
        if outcome == 'timeout':
            # 门禁/测试超时（被杀≠红）：不消耗返工次数、不自动派实施，
            # 交主管判断——continue 重新集成（反馈 00c871b0）
            core._toJudgment(wi, '集成门禁超时（%s，疑似被杀/资源紧）：未计返工，'
                             '请主管判断（continue=重新集成，可先避开并发门禁）'
                             % ((detail or {}).get('step') or 'gates'))
            return
        step = (detail or {}).get('step') or 'gates'
        out = (detail or {}).get('out') or ''
        if not core._beginAttempt(wi):
            core._toJudgment(wi, '集成失败（%s）且返工次数已达上限' % step)
            return
        err = workitem_state.transition(wi, workitem_state.IMPLEMENTING,
                                        '集成失败（%s 不绿），返工' % step,
                                        task=wi.get('implTask') or '')
        core._save(wi)
        if not err:
            workitem_actions.sendToImpl(
                wi, workitem_prompts.integrateFailMessage(step, out),
                '集成失败')


def _closeOutSafe(wi):
    """收尾兜异常：关任务/拆 worktree 失败不该拦住终态与通知。"""
    try:
        workitem_actions.closeOut(wi)
    except Exception as e:
        log.warning('closeOut %s failed: %s', wi.get('id'), e)


def _notifyIntegrated(wi, commit):
    """§2b 集成后通知：足迹有交集、正在实施的工作项收到"提交前先 merge main"。"""
    mine = wi.get('footprintActual') or wi.get('footprint') or []
    shared_files = (core._project(wi) or {}).get('sharedFiles') or []
    for other in workitem_store.repo.list():
        if other.get('id') == wi.get('id') \
                or other.get('state') != workitem_state.IMPLEMENTING \
                or other.get('projectId') != wi.get('projectId'):
            continue
        if not any(workitem_state.footprintsIntersect(p, q, shared_files)
                   for p in mine for q in (other.get('footprint') or [])):
            continue
        task = core._implTask(other)
        if task is None or core._ended(task):
            continue
        try:
            tasks_api.deliverMessage(
                task, 'main 已含《%s》（%s），你与本工作项共享足迹：'
                      '提交前请先 git merge %s（让 HEAD 一起前移）；'
                      '不要用 git checkout/restore %s -- . 或 git reset——'
                      '那只会刷 index/工作区，HEAD 仍是旧基点，提交会把 main '
                      '的改动夹带进本分支。'
                      % (wi.get('title') or wi.get('id'), (commit or '')[:12],
                         core._project(other).get('mainBranch') or 'main',
                         core._project(other).get('mainBranch') or 'main'),
                'queue', by=core.ENGINE_BY)
        except Exception as e:
            log.info('notify integrated -> %s failed: %s', other.get('id'), e)
