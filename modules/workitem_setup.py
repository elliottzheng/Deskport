# -*- coding: utf-8 -*-
"""工作项创建与调度（批次 G2）：worktree/分支、足迹排队、验收任务。

create()：校验 → 平台建 worktree 与分支（不经智能体）→ 规格副本落盘 →
落卡 → 调度。_schedule() 是 §2b 的并行闸门：同项目足迹有交集的工作项
不并行实施，后来者进 queued 并在指挥台显示在等谁、共享什么。
"""
import logging
import os

from modules import agent_nodes, model_availability, tasks_api
from modules import workitem_git, workitem_integrate
from modules import task_effort, workitem_prompts, workitem_projects, workitem_sessions, workitem_state
from modules import workitem_store, workitem_view
from modules import workitem_core as core

log = logging.getLogger('workitem-setup')


def _worktreePath(project, name):
    """按执行点拼 worktree 路径。

    本机执行点用 os.path.join；远端是 POSIX 路径——hub 跑在 Windows 上，
    os.path.join('/mnt/.../.wt', 'wi-x.verify') 会拼出反斜杠，在节点上
    变成字面量目录名（2026-11-30 反馈 d91dd251）。
    """
    root = str(project.get('worktreeRoot') or '')
    if str(project.get('node') or 'local') == 'local':
        return os.path.join(root, name)
    return root.rstrip('/') + '/' + name


def _remoteSpecText(project, specPath):
    """远端项目 + 仓库内 specPath：经节点通道读回规格全文。

    返回 (text, '') 或 ('', 错误说明)。路径已过 specInsideProject（在仓库内、
    对端有对应物）才会走到这里；读不到/超长都给出可操作说明（反馈
    8530447f：主管照 talent 的用法 `wi new --spec /mnt/.../P0.md` 直接可用）。
    """
    from modules import node_exec
    code, text = node_exec.readText(project.get('node'), specPath)
    if code != 0:
        return '', ('读不到执行点 %s 上的规格文件 %s（exit=%s）：确认路径在该'
                    '机器上；或改用 specText 传规格全文'
                    % (project.get('node'), specPath, code))
    if len(text) > workitem_state.SPEC_TEXT_MAX:
        return '', ('规格全文超长（%d > %d 字）：请精简或拆分，或改用 specText '
                    '传精华版' % (len(text), workitem_state.SPEC_TEXT_MAX))
    return text, ''


def create(data):
    """POST /api/workitems 的核心。返回 (payload, status)。

    worktree 建失败（分支重名/磁盘/权限）直接 400 并不留半张卡；specPath
    读不到不拦（specText 场景本来就没有文件）。
    """
    clean, errors = workitem_state.validateCreate(data or {})
    if errors:
        return {'error': '工作项参数不符合要求', 'fields': errors}, 400
    project = workitem_projects.repo.get(str((data or {}).get('projectId') or ''))
    if project is None:
        # 404 带回可用项目：wi new 的 --project 说明一直指向 GET
        # /api/settings/projects，但主管猜不中 id 时没有任何发现通道
        # （2026-11-17 拔尖人才反馈）——这里直接把清单给出来
        available = [{'id': p.get('id') or '', 'name': p.get('name') or '',
                      'repoPath': p.get('repoPath') or ''}
                     for p in workitem_projects.repo.list()]
        return {'error': '项目不存在: %s' % (data or {}).get('projectId'),
                'availableProjects': available}, 404
    # 规格归属：绝对路径且必须在项目仓库内——否则实施方会在错误仓库里
    # 对着不相干的规格开工（相对路径的服务端 CWD 不可预期，正是 11-17
    # 那次误派的形态）。仓库外规格走 specText 传全文
    if clean['specPath'] and not workitem_projects.specInsideProject(
            clean['specPath'], project):
        return {'error': 'specPath 不在项目 %s 的仓库内（%s）：规格必须'
                '属于被派工的仓库；请用绝对路径，仓库外规格改用 specText '
                '传全文' % (project.get('id'), project.get('repoPath'))}, 400
    if str(project.get('node') or 'local') != 'local' and clean['specPath']:
        # 远端项目的 repo 在节点上。仓库内的规格文件（path 已过
        # specInsideProject，对端有对应物）经节点通道读回当 specText——
        # 主管照 talent 的用法 `wi new --spec /mnt/.../P0.md` 直接可用
        # （2026-11-30 反馈 8530447f）；仓库外的一律不收，提示改传全文。
        text, specErr = _remoteSpecText(project, clean['specPath'])
        if specErr:
            return {'error': specErr}, 400
        clean['specPath'] = ''
        clean['specText'] = text
    lead = str((data or {}).get('lead') or '').strip()
    if lead and not _leadExists(lead):
        return {'error': '主管不存在: %s' % lead}, 400
    implEffort = str((data or {}).get('implEffort') or '').strip().lower()
    verifyEffort = str((data or {}).get('verifyEffort') or '').strip().lower()
    for _label, _model, _effort in (
            ('实施', clean['implModel'], implEffort),
            ('验收', clean['verifyModel'], verifyEffort)):
        err, opts = task_effort.validate(project.get('node') or 'local',
                                         _model, _effort)
        if err:
            return {'error': err, 'efforts': opts}, 400
    node = project.get('node') or 'local'
    decl = agent_nodes.nodeModelDecl(node)
    for _model in (clean['implModel'], clean['verifyModel']):
        if _model and decl['models'] and _model not in decl['models']:
            avail = model_availability.nodeModelStatus(node)
            return {'error': '执行点 %s 不支持模型 %s'
                              % (decl['name'], _model),
                    'model': _model,
                    'usableModels': avail['usableModels'],
                    'probedModelStatus': avail['modelStatus'].get(_model)}, 400
        err, avail = model_availability.modelPreflight(node, _model)
        if err:
            return {'error': err, 'model': _model,
                    'usableModels': avail['usableModels'],
                    'probedModelStatus': avail['modelStatus'].get(_model)}, 400
    wid = workitem_store.newId()
    worktree = _worktreePath(project, wid)
    branch = 'wi/%s' % wid
    repo = project.get('repoPath') or ''
    with core._lock:
        try:
            with workitem_git.useNode(project.get('node')):
                workitem_git.worktreeAdd(repo, worktree, branch,
                                         project.get('mainBranch') or 'main')
                core._writeSpecCopy(worktree, clean['specPath'], clean['specText'])
        except workitem_git.GitError as e:
            with workitem_git.useNode(project.get('node')):
                workitem_git.worktreeRemove(repo, worktree)
            return {'error': '建 worktree 失败：%s' % e}, 400
        except OSError as e:
            workitem_git.worktreeRemove(repo, worktree)
            return {'error': '写规格副本失败：%s' % e}, 400
        tmpDir = os.path.join(os.path.dirname(workitem_store.storePath()),
                              'workitem_logs', 'tmp', wid)
        try:
            os.makedirs(tmpDir, exist_ok=True)
        except OSError:
            tmpDir = ''
        wi = workitem_store.repo.create({
            'id': wid, 'projectId': project['id'], 'lead': lead,
            'title': clean['title'] or _defaultTitle(clean),
            'specPath': clean['specPath'], 'specText': clean['specText'],
            'branch': branch, 'worktree': worktree,
            'implModel': clean['implModel'], 'verifyModel': clean['verifyModel'],
            'implEffort': implEffort, 'verifyEffort': verifyEffort,
            'implSessionFrom': clean.get('implSessionFrom') or '',
            'verifySessionFrom': clean.get('verifySessionFrom') or '',
            'maxAttempts': clean['maxAttempts'],
            'footprint': clean['footprint'],
            'forceParallel': clean['forceParallel'], 'tmpDir': tmpDir})
        _schedule(wi)
    return {'ok': True, 'workItem': workitem_view.brief(wi),
            'project': project['id']}, 201


def _leadExists(lead):
    from modules import leads_store          # 延迟导入：core 已 import，这里只取存在性
    return leads_store.get(lead) is not None


def _defaultTitle(clean):
    if clean['specPath']:
        return os.path.splitext(os.path.basename(clean['specPath']))[0][:40]
    first = (clean['specText'] or '').strip().splitlines()
    return (first[0] if first else '未命名工作项')[:40]


# ---------------------------------------------------------------- 调度（§2b）

def _schedule(wi):
    """足迹有交集的在跑工作项 → queued；无交集（或主管显式并行）→ 开工。"""
    project = core._project(wi)
    shared_files = project.get('sharedFiles') or []
    blockers, share = [], []
    for other in workitem_store.repo.list():
        if other.get('id') == wi.get('id') or other.get('state') not in (
                workitem_state.IMPLEMENTING, workitem_state.VERIFYING):
            continue
        if other.get('projectId') != wi.get('projectId'):
            continue
        hit = [p for p in (wi.get('footprint') or [])
               for q in (other.get('footprint') or [])
               if workitem_state.footprintsIntersect(p, q, shared_files)]
        if hit:
            blockers.append(other)
            share.extend(hit)
    if blockers and not wi.get('forceParallel'):
        wi['queuedFor'] = blockers[0].get('id') or ''
        wi['queuedShare'] = sorted(set(share))[:10]
        core._save(wi)
        return False
    reason = '调度放行'
    if wi.get('forceParallel') and blockers:
        reason += '（主管显式 --force-parallel，与 %s 并行）' % blockers[0].get('id')
    err = workitem_state.transition(wi, workitem_state.IMPLEMENTING, reason)
    if err:
        core._toJudgment(wi, '调度失败：%s' % err)
        return False
    if not int(wi.get('attempt') or 0):
        wi['attempt'] = 1
    core._save(wi)
    return core._startImpl(wi, project, reuseSession=True) is not None


def verifyTarget(wi, project):
    """验收目标永远取当前分支 tip；读不到时才由调用方回落旧元数据。"""
    worktree = wi.get('worktree') or ''
    target = workitem_git.head(worktree)
    if not target:
        code, out = workitem_git.run(project.get('repoPath') or '',
                                     ['rev-parse', wi.get('branch') or ''],
                                     check=False)
        target = out.strip().splitlines()[0] if code == 0 and out.strip() else ''
    base = workitem_git.mergeBase(project.get('repoPath') or '',
                                  project.get('mainBranch') or 'main',
                                  target) if target else ''
    return target, base


def _reverifyText(target, base, extra=''):
    text = workitem_prompts.reverifyMessage(target, base)
    if extra:
        text += '\n\n【主管说明】%s' % extra
    return text


def _ensureVerify(wi, project, target, base, extra=''):
    """建/复用验收任务（规格 §2）。

    - 活着：复用同一验收会话（worktree 切到新 commit + 发重验消息）；
    - 已关闭：先用其 kimiSessionId 接回原验收会话（规格"同理接回"），
      接回失败才新开会话（平台验方模板自含规格/target/基线/次数）；
    - 从没有过验收任务：按平台验方模板新建（--detach 到 target）。
    """
    verifyWorktree = wi.get('verifyWorktree') or _worktreePath(
        project, '%s.verify' % wi.get('id'))
    wi['verifyWorktree'] = verifyWorktree
    vtask = core._verifyTask(wi)
    if vtask is not None and not core._ended(vtask):
        if vtask.get('status') in ('running', 'queued'):
            # 新交付不能丢：验方正忙时记下待重验目标，等它这轮结束由
            # pipeline 再切（反馈 79e3088e：验收必须绑定具体 commit）
            meta = wi.setdefault('verifyMeta', {}).setdefault(vtask['id'], {})
            if meta.get('target') != target:
                pending = {'taskId': vtask['id'],
                           'target': target, 'base': base}
                if extra:
                    pending['extra'] = extra
                wi['verifyPending'] = pending
                core._save(wi)
            elif extra:
                from modules import workitem_actions
                workitem_actions._sendToTask(
                    vtask, wi, '【主管说明】%s' % extra, '主管放行',
                    kind='verify')
            return
        try:
            workitem_git.checkoutDetached(verifyWorktree, target)
        except workitem_git.GitError as e:
            core._toJudgment(wi, '验收 worktree 切到 %s 失败：%s'
                             % (target[:12], e))
            return
        core._writeSpecCopy(verifyWorktree, wi.get('specPath') or '',
                            wi.get('specText') or '')
        meta = wi.setdefault('verifyMeta', {}).setdefault(vtask['id'], {})
        meta['target'] = target
        meta['base'] = base
        wi['lastImplCommit'] = target
        err = workitem_state.transition(wi, workitem_state.VERIFYING,
                                        '返工后再验收（复用同一验收会话）',
                                        task=vtask['id'], commit=target)
        core._save(wi)
        if err:
            core._toJudgment(wi, '返回验收态失败：%s' % err)
            return
        from modules import workitem_actions    # 延迟导入：actions → core，不成环
        workitem_actions._sendToTask(
            vtask, wi, _reverifyText(target, base, extra),
            '返工后再验收')
        return
    # 先建/切 worktree 再落规格副本——反序会让 makedirs 占住路径，git add 报
    # "already exists"（实测：2026-11-15 流水线首跑）
    try:
        # 先试复用（目录在且 git 认它）：切到新 target 即可。目录不存在/
        # git 不认都落 GitError，走 add 的幂等恢复（remove --force + prune
        # + 孤儿目录清理）。不能用 hub 侧 os.path.isdir 判断远端 worktree——
        # 反馈 760c9b7e：那对 Linux 路径永远 False，复用分支被整个跳过，
        # add 又撞 already exists（exit 128）回到 needs_judgment。
        try:
            workitem_git.checkoutDetached(verifyWorktree, target)
        except workitem_git.GitError:
            workitem_git.worktreeAddDetached(
                project.get('repoPath') or '', verifyWorktree, target)
    except workitem_git.GitError as e:
        core._toJudgment(wi, '验收 worktree 准备失败：%s' % e)
        return
    core._writeSpecCopy(verifyWorktree, wi.get('specPath') or '',
                        wi.get('specText') or '')
    # 终态验收任务：先接回原会话；接回失败（在忙/会话丢了）才新开。
    # 首次验收还可显式复用前序工作项验收会话（默认 fork，失败回落新会话）。
    kimiId = ''
    if vtask is not None:
        kimiId = ((vtask.get('sessionId') or '').strip()
                  or (vtask.get('kimiSessionId') or '').strip())
    vid = ''
    fallbackReason = ''
    if kimiId:
        vid = _createVerifyTask(
            wi, project, target, base, kimiSessionId=kimiId, quiet=True,
            prompt=_reverifyText(target, base, extra))
    reuse = workitem_sessions.resolve(wi, 'verify') if vtask is None else None
    if reuse and reuse.get('kimiSessionId'):
        vid = _createVerifyTask(
            wi, project, target, base,
            kimiSessionId=reuse.get('kimiSessionId') or '', fork=True,
            quiet=True, extra=extra)
        if vid:
            workitem_sessions.record(wi, 'verify', reuse, mode='fork')
        else:
            fallbackReason = '复用失败：建验收任务未成功；回落新会话'
    if not vid and vtask is None:
        workitem_sessions.record(
            wi, 'verify', reuse or {'mode': 'new', 'reason': '未指定来源'},
            mode='new', reason=fallbackReason or (reuse or {}).get('reason') or '')
    if not vid:
        vid = _createVerifyTask(wi, project, target, base, extra=extra)
    if not vid:
        return                      # _createVerifyTask 已转 needs_judgment
    err = workitem_state.transition(
        wi, workitem_state.VERIFYING,
        '返工后再验收（接回原验收会话）' if kimiId else '实施交付，建验收任务',
        task=vid, commit=target)
    core._save(wi)
    if err:
        core._toJudgment(wi, '进入验收态失败：%s' % err)


def _createVerifyTask(wi, project, target, base, kimiSessionId='', quiet=False,
                      prompt='', fork=False, extra=''):
    """建一张验收任务卡（expects=verify）。返回任务 id；失败转判断返回 ''。

    quiet=True（接回尝试）：失败不转判断，交还调用方决定是否新开。
    """
    verifyWorktree = wi.get('verifyWorktree') or ''
    gates = workitem_integrate.resolveCmd(project.get('gatesCmd') or '',
                                          verifyWorktree, '')
    tests = workitem_integrate.resolveCmd(project.get('testCmd') or '',
                                          verifyWorktree, '')
    policy = dict(project.get('policy') or {})
    # 验方只读不提交：只放行自己的 detached worktree
    policy['allowPaths'] = [verifyWorktree]
    if not prompt:
        prompt = workitem_prompts.verifyPrompt(
            wi, project, core._specInTree(verifyWorktree), target, base,
            int(wi.get('attempt') or 1), gates, tests)
    if extra:
        prompt += '\n\n【主管说明】%s' % extra
    with core._taskCtx(wi.get('lead') or ''):
        payload, code = tasks_api.createTaskResponse({
            'prompt': prompt,
            'node': project.get('node') or 'local',
            'cwd': verifyWorktree, 'model': wi.get('verifyModel') or '',
            'effort': wi.get('verifyEffort') or '',
            'mode': 'default', 'policy': policy, 'expects': 'verify',
            'title': '%s · 验收' % (wi.get('title') or wi.get('id')),
            'workItemId': wi.get('id') or '',
            'kimiSessionId': kimiSessionId, 'fork': fork}, start=True)
    if code >= 400:
        if not quiet:
            core._toJudgment(wi, '建验收任务失败（%s）：%s'
                             % (code, (payload or {}).get('error') or ''))
        return ''
    vid = (payload.get('task') or {}).get('id') or ''
    wi.setdefault('verifyTasks', []).append(vid)
    wi.setdefault('verifyMeta', {})[vid] = {'target': target, 'base': base,
                                            'attempt': int(wi.get('attempt') or 1)}
    wi['lastImplCommit'] = target
    return vid
