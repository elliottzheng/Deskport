# -*- coding: utf-8 -*-
"""集成作业（批次 G2）：平台作业，不经智能体——主仓 merge → gates → tests
→ 全绿提交合并、任一失败 abort 并把输出发回实施任务（规格 §2）。

同一项目的集成串行排队（§2b 收尾）：一把每项目一个的锁，作业线程先拿锁
再动主仓——两个工作项同时集成会互相踩 merge 状态。输出完整写工作项日志
（workitem_store.appendLog），返工消息只带截尾 4KB。

结果经回调交回流水线（单一写者仍是 workitem_pipeline）：done(wid, outcome,
detail)，outcome ∈ ok（detail=commit）/ sync（合并冲突，回同步路径）/
rework（门禁或测试红，detail={step,out}）。本模块不 import tasks_* / Flask。
"""
import logging
import shutil
import subprocess
import tempfile
import threading
import time

from modules import workitem_git, workitem_store

log = logging.getLogger('workitem-integrate')

GATES_TIMEOUT = 900
TEST_TIMEOUT = 1800
REWORK_OUT_MAX = 4096

_locks = {}
_locksGuard = threading.Lock()


def projectLock(projectId):
    with _locksGuard:
        if projectId not in _locks:
            _locks[projectId] = threading.Lock()
        return _locks[projectId]


def resolveCmd(cmd, repo, tmp):
    """项目命令里的 {repo}/{tmp} 占位符替换。"""
    return (cmd or '').replace('{repo}', repo).replace('{tmp}', tmp or '')


def _runShell(cmd, cwd, timeout):
    """跑项目命令（字符串，shell 执行）。Windows 不弹窗；超时强杀。"""
    try:
        proc = subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True,
                              text=True, encoding='utf-8', errors='replace',
                              timeout=timeout,
                              creationflags=getattr(subprocess,
                                                    'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired as e:
        out = (e.stdout if isinstance(e.stdout, str) else '') \
            + (e.stderr if isinstance(e.stderr, str) else '')
        return 'timeout', out[-workitem_git.MAX_OUT:]
    out = ((proc.stdout or '') + (proc.stderr or ''))
    return ('ok' if proc.returncode == 0 else 'fail'), out


def _runOnNode(node, cmd, cwd, timeout):
    """远端执行点：经 modules.node_exec（SSH 通道）跑项目命令。"""
    from modules import node_exec
    try:
        code, out = node_exec.run(node, cmd, timeout, cwd or '')
    except RuntimeError as e:
        return 'fail', str(e)
    if code == 'timeout':
        return 'timeout', out
    return ('ok' if code == 0 else 'fail'), out


def _step(wid, name, cmd, cwd, timeout, tmp, project=None):
    """跑一段并记日志；返回 (status, out)。项目 node 非 local 时走 SSH。"""
    resolved = resolveCmd(cmd, cwd, tmp)
    node = str((project or {}).get('node') or 'local')
    where = '' if node == 'local' else (' @%s' % node)
    workitem_store.appendLog(wid, '\n===== %s%s =====\n$ %s\n'
                             % (name, where, resolved))
    started = time.monotonic()
    if node == 'local':
        status, out = _runShell(resolved, cwd, timeout)
    else:
        status, out = _runOnNode(node, resolved, cwd, timeout)
    workitem_store.appendLog(wid, (out or '(无输出)')[-workitem_git.MAX_OUT:])
    workitem_store.appendLog(wid, '----- %s: %s（%.1fs）'
                             % (name, status, time.monotonic() - started))
    return status, out


def _restartDev(wid, project, repo, tmp):
    """项目级 DEV 重启钩子；未配置时空操作。"""
    cmd = project.get('devRestartCmd') or ''
    if not cmd:
        return 'ok', ''
    timeout = int(project.get('devRestartTimeoutSec') or 120)
    return _step(wid, 'dev-restart', cmd, repo, timeout, tmp, project)


def _abortAndRestoreDev(repo, wid, project, tmp):
    workitem_git.mergeAbort(repo)
    try:
        _restartDev(wid, project, repo, tmp)
    except Exception as e:
        log.warning('dev restore after abort %s failed: %s', wid, e)


def _appendHandover(wid, project, commit):
    """合并后平台把交接追加到项目 handoverPath (WI 交接内嵌, 不靠智能体自觉)。"""
    path = str(project.get('handoverPath') or '').strip()
    if not path or (project.get('node') or 'local') != 'local':
        return
    try:
        wi = workitem_store.repo.get(wid) or {}
        result = wi.get('lastImplResult') or wi.get('implResult') or wi.get('result') or {}
        with open(path, 'a', encoding='utf-8') as f:
            f.write('\n## %s %s\n- 合并提交: %s\n- 摘要: %s\n- 风险: %s\n' % (
                wid, wi.get('title') or '', commit,
                result.get('summary') or '', '; '.join(result['risks']) if isinstance(result.get('risks'), list) and result['risks'] else (result.get('risks') or '无')))
        workitem_store.appendLog(wid, '交接已追加到 %s' % path)
    except Exception as e:  # noqa: BLE001 交接失败不回滚合并
        workitem_store.appendLog(wid, '交接追加失败: %s' % e)


def start(wid, project, branch, done):
    """起集成作业（后台线程；同项目串行）。done(wid, outcome, detail) 回流水线。"""
    thread = threading.Thread(target=_job,
                              args=(wid, project, branch, done),
                              daemon=True, name='wi-integrate-%s' % wid)
    thread.start()
    return thread


def _job(wid, project, branch, done):
    """作业入口：整段 git / 门禁 / 测试都在项目的执行点上下文里跑。"""
    with workitem_git.useNode(project.get('node')):
        return _jobBody(wid, project, branch, done)


def _jobBody(wid, project, branch, done):
    repo = project.get('repoPath') or ''
    lock = projectLock(project.get('id') or '')
    acquired = lock.acquire(timeout=6 * 3600)
    if not acquired:
        done(wid, 'rework', {'step': 'queue',
                        'out': '集成排队超时（同项目另一集成跑了 6 小时？）'})
        return
    tmp = ''
    try:
        workitem_store.appendLog(wid, '\n########## 集成开始 %s ##########'
                                 % time.strftime('%F %T'))
        clean, detail = workitem_git.cleanupStaleMerge(repo, branch)
        if not clean:
            done(wid, 'rework', {'step': 'merge-cleanup', 'out': detail})
            return
        if detail:
            workitem_store.appendLog(wid, detail)
        ok, out = workitem_git.mergeNoCommit(repo, branch)
        if not ok:
            workitem_git.mergeAbort(repo)
            workitem_store.appendLog(wid, out[-4000:])
            if '<<<<<<<' in out or 'CONFLICT' in out \
                    or 'Automatic merge failed' in out:
                done(wid, 'sync', out[-4000:])   # §2b：main 又动了 → 回同步
            else:
                done(wid, 'rework', {'step': 'merge', 'out': out[-REWORK_OUT_MAX:]})
            return
        tmp = tempfile.mkdtemp(prefix='wi-integrate-')
        status, out = _restartDev(wid, project, repo, tmp)
        if status != 'ok':
            workitem_git.mergeAbort(repo)
            done(wid, 'rework', {'step': 'dev-restart', 'out': out[-REWORK_OUT_MAX:]})
            return
        gateTimeout = int(project.get('gateTimeoutSec') or GATES_TIMEOUT)
        status, out = _step(wid, 'gates', project.get('gatesCmd') or 'true',
                            repo, gateTimeout, tmp, project)
        if status == 'timeout':
            # 门禁超时/被杀 ≠ 代码红：不计返工、不自动派实施，交主管判断
            # （反馈 00c871b0：并发跑门禁时 pyright 被 Terminated，平台却判
            # 「gates 不绿」自动返工，复跑全绿）
            _abortAndRestoreDev(repo, wid, project, tmp)
            done(wid, 'timeout', {'step': 'gates',
                                  'out': out[-REWORK_OUT_MAX:]})
            return
        if status != 'ok':
            _abortAndRestoreDev(repo, wid, project, tmp)
            done(wid, 'rework', {'step': 'gates', 'out': out[-REWORK_OUT_MAX:]})
            return
        status, out = _step(wid, 'tests', project.get('testCmd') or 'true',
                            repo, TEST_TIMEOUT, tmp, project)
        if status == 'timeout':
            _abortAndRestoreDev(repo, wid, project, tmp)
            done(wid, 'timeout', {'step': 'tests',
                                  'out': out[-REWORK_OUT_MAX:]})
            return
        if status != 'ok':
            _abortAndRestoreDev(repo, wid, project, tmp)
            done(wid, 'rework', {'step': 'tests', 'out': out[-REWORK_OUT_MAX:]})
            return
        commit = workitem_git.commitMerge(
            repo, 'Merge workitem %s（批次 G2 集成作业）' % wid)
        workitem_store.appendLog(wid, '----- 合并已提交：%s' % commit)
        _appendHandover(wid, project, commit)
        done(wid, 'ok', commit)
    except Exception as e:      # 作业自己炸了：abort 保主仓干净，交回流水线
        log.warning('integrate job %s failed: %s', wid, e)
        _abortAndRestoreDev(repo, wid, project, tmp)
        workitem_store.appendLog(wid, '作业异常：%s' % e)
        done(wid, 'rework', {'step': 'job',
                        'out': '集成作业异常：%s' % str(e)[:REWORK_OUT_MAX]})
    finally:
        lock.release()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
