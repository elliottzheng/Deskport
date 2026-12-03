# -*- coding: utf-8 -*-
"""结果流转（批次 G2）：实施结果 → 同步 → 验收；验收结论 → 集成/返工/判断。

这里是规格 §2 的两张表：processImplResult（有 questions → 判断；否则
同步 main，冲突发回、无冲突建/复用验收任务）与 processVerdict（pass →
集成；rework → mustFix 发回同一实施任务、attempt+1；needs_judgment 或
到顶 → 判断）。状态只经 workitem_state.transition 改，每次迁移带原因与
关联任务/提交进 history。
"""
import logging

from modules import workitem_git, workitem_integrate, workitem_prompts
from modules import workitem_state, workitem_store
from modules import workitem_core as core
from modules import workitem_actions, workitem_setup

log = logging.getLogger('workitem-flow')


def processImplResult(wi, task):
    project = core._project(wi)
    res = task.get('result') or {}
    core._markSeen(wi, task)
    wi['lastImplResult'] = dict(res)
    wi['earlyStreak'] = 0            # 真交付了一次：提前收工连续计数清零
    questions = res.get('questions') or []
    if questions:
        core._toJudgment(wi, '实施方有 %d 个问题要主管拍板：%s'
                         % (len(questions), '；'.join(questions)[:160]),
                         frm=workitem_state.IMPLEMENTING)
        return
    worktree = wi.get('worktree') or ''
    head = workitem_git.head(worktree)
    submitted = (res.get('commit') or '').strip()
    if head and submitted and submitted != head and not workitem_git.isAncestor(
            project.get('repoPath') or '', submitted, head):
        core._toJudgment(wi, '实施交付提交 %s 不在当前工作树 HEAD %s 的历史中，'
                         '可能交付了旧提交或工作树被重置；平台暂停验收，请主管核对。'
                         % (submitted[:12], head[:12]),
                         frm=workitem_state.IMPLEMENTING)
        return
    target = head or submitted
    if not target:
        core._toJudgment(wi, '实施结果没有 commit，且工作树读不到 HEAD')
        return
    previous = wi.get('lastImplCommit') or ''
    if previous and target == previous:
        core.taskStatus(task, '实施交付提交 %s 未变化；平台等待新的提交后再验收'
                        % target[:12])
        workitem_actions.sendToImpl(
            wi, '本次交付提交 %s 与上次相同，平台不会重复验收/集成。请完成修复并'
                '产生新提交后再 submit_result。' % target[:12], '提交未变化')
        return
    if head and submitted and submitted != head:
        core.taskStatus(
            task, '实施交付提交 %s 不是当前分支 HEAD，验收以 %s 为准'
            % (submitted[:12], head[:12]))
    # 足迹校正（§2b）：用实际 diff 更新声明
    base = workitem_git.mergeBase(project.get('repoPath') or '',
                                  project.get('mainBranch') or 'main', target)
    if base:
        actual = workitem_git.diffFiles(worktree, base)
        if actual:
            wi['footprintActual'] = actual
    # 交付前暂存区必须干净（反馈 e42169d5：HEAD 仍是旧基点，但 index/
    # 工作区被刷成后续 master 内容——merge 会把 main 改动以本分支提交
    # 形式夹带，污染审查 diff）。fail-closed：交主管处理，不猜。
    if workitem_git.indexDirty(worktree):
        core._toJudgment(wi, '实施交付前工作树有已暂存改动（HEAD %s）：'
                         '平台暂停同步 main，避免把 main 内容以本分支提交形式夹带。'
                         '请先 git reset --mixed HEAD 或提交后再继续。' % target[:12],
                         frm=workitem_state.IMPLEMENTING)
        return
    # 未暂存的跟踪文件改动与未跟踪文件同样不属于已提交交付（反馈
    # a2fb4426）：只拦本工作项足迹内的脏路径，避免无关本地文件误伤。
    dirtyScope = list(wi.get('footprint') or []) \
        + list(wi.get('footprintActual') or [])
    dirty = [p for p in workitem_git.dirtyFiles(worktree)
             if workitem_state.footprintHits(dirtyScope, p)]
    if dirty:
        core._toJudgment(wi, '实施交付前工作树有未提交的足迹改动（HEAD %s）：%s。'
                         '平台暂停同步 main，验收只接受已提交内容；请先提交或清理'
                         '这些改动后再继续。'
                         % (target[:12], '、'.join(dirty[:8])),
                         frm=workitem_state.IMPLEMENTING)
        return
    # 基线 commit 本身不是交付：即使工作树干净，也不能拿它建验收 worktree。
    if base and target == base:
        core._toJudgment(wi, '实施交付提交 %s 与基线 %s 相同，没有已提交差异；'
                         '平台暂停验收，请先提交实际改动后再交付。'
                         % (target[:12], base[:12]),
                         frm=workitem_state.IMPLEMENTING)
        return
    # 验收前先同步 main（§2b）：有冲突发回实施任务解决（算一次 attempt）
    ok, out = workitem_git.mergeMain(worktree,
                                     project.get('mainBranch') or 'main')
    if not ok:
        if not core._beginAttempt(wi):
            core._toJudgment(wi, '同步 main 冲突且返工次数已达上限（%d/%d）'
                             % (wi.get('attempt'), wi.get('maxAttempts')))
            return
        err = workitem_state.transition(wi, workitem_state.IMPLEMENTING,
                                        '同步 main 冲突，发回实施方',
                                        task=task['id'])
        core._save(wi)
        if not err:
            workitem_actions.sendToImpl(
                wi, workitem_prompts.syncConflictMessage(
                    wi.get('footprintActual') or wi.get('footprint') or [],
                    out), '同步冲突')
        return
    # §2b：验收对象是"已含最新 main 的提交"——同步成功后的 worktree 新 HEAD
    # （合并提交），不是交付时的旧 commit；基线同步重算（= main 头）
    synced = workitem_git.head(worktree)
    if synced:
        target = synced
        freshBase = workitem_git.mergeBase(
            project.get('repoPath') or '',
            project.get('mainBranch') or 'main', target)
        if freshBase:
            base = freshBase
    wi['lastImplCommit'] = target
    workitem_setup._ensureVerify(wi, project, target, base)


def processVerdict(wi, task):
    project = core._project(wi)
    res = task.get('result') or {}
    expected = (wi.get('verifyMeta') or {}).get(task.get('id') or '', {}).get('target') or ''
    got = str(res.get('target') or '')
    if expected and got and not (expected.startswith(got) or got.startswith(expected)):
        core._markSeen(wi, task)
        core._toJudgment(wi, '验收结论针对旧提交 %s，当前验收目标 %s，已作废'
                         % (got[:12], expected[:12]),
                         frm=workitem_state.VERIFYING)
        return
    core._markSeen(wi, task)
    wi['lastVerdict'] = dict(res)
    wi['earlyStreak'] = 0            # 验收真交了结论：连续计数清零
    verdict = res.get('verdict') or ''
    if verdict == 'pass':
        failed = (wi.get('integration') or {}).get('failedCommit') or ''
        target = str(res.get('target') or expected or '')
        if failed and target and (target.startswith(failed) or failed.startswith(target)):
            core._toJudgment(wi, '验收目标 %s 与上次集成失败提交 %s 相同，平台不自动'
                             '重复集成；请主管决定重新集成或返工。'
                             % (target[:12], failed[:12]),
                             frm=workitem_state.VERIFYING)
            return
        wi['integration']['log'] = workitem_store.logPath(wi['id'])
        err = workitem_state.transition(wi, workitem_state.INTEGRATING,
                                        '验收通过，开始集成',
                                        task=task['id'],
                                        commit=res.get('target') or '')
        core._save(wi)
        if err:
            core._toJudgment(wi, '进入集成态失败：%s' % err)
            return
        workitem_integrate.start(wi['id'], project, wi.get('branch') or '',
                                 _verdictDone)
        return
    if verdict == 'needs_judgment':
        core._toJudgment(wi, '验收方结论：需要人判断——%s'
                         % (res.get('summary') or '（无摘要）')[:160],
                         frm=workitem_state.VERIFYING)
        return
    # rework：mustFix 发回同一个实施任务（§2）
    mustFix = res.get('mustFix') or []
    if not core._beginAttempt(wi):
        core._toJudgment(wi, '返工次数已达上限（%d/%d），未修完：%s'
                         % (wi.get('attempt'), wi.get('maxAttempts'),
                            '；'.join(mustFix)[:160]))
        return
    err = workitem_state.transition(wi, workitem_state.IMPLEMENTING,
                                    '验收退回，返工回同一实施会话',
                                    task=wi.get('implTask') or '',
                                    attempt=wi.get('attempt'))
    core._save(wi)
    if err:
        core._toJudgment(wi, '返回实施态失败：%s' % err)
        return
    workitem_actions.sendToImpl(
        wi, workitem_prompts.reworkMessage(mustFix), '返工')


def _verdictDone(wid, outcome, detail):
    from modules import workitem_pipeline     # 延迟导入：单一写者在 pipeline
    workitem_pipeline.integrationDone(wid, outcome, detail)
