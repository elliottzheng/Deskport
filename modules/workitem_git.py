# -*- coding: utf-8 -*-
"""平台侧 git 执行（批次 G2）：worktree/分支/合并/差异，全部由平台跑，
不经智能体（规格 §2）。本机执行点用子进程直跑 git；**远端执行点**（项目
node=agentNode，例如 ai-xmyz）经 SSH 通道执���同一条 git 命令——节点上要有
git 与仓库路径（批次 REMOTE 起支持，见 workitem_projects.validate）。

命令一律走 run()：argv 列表（不做 shell 拼接，避免引号地狱）、cwd 指向
目标仓库、超时强杀（Windows 上 taskkill /T /F 按 PID 杀进程树——只杀自己
起的这一棵）。输出按 (exit, text) 返回，截断到 MAX_OUT 防日志爆炸。
"""
import contextlib
import logging
import os
import shlex
import shutil
import subprocess
import threading

log = logging.getLogger('workitem-git')

MAX_OUT = 64 * 1024
DEFAULT_TIMEOUT = 120

if os.name == 'nt':
    CREATE_NO_WINDOW = 0x08000000
else:
    CREATE_NO_WINDOW = 0


class GitError(Exception):
    """git 执行失败（非零退出或起不来）。带 exit 与输出尾部。"""

    def __init__(self, args, code, out):
        self.args_ = args
        self.exit = code
        self.out = out
        super().__init__('git %s 失败（exit=%s）：%s'
                         % (' '.join(args[:3]), code, (out or '')[-400:]))


_ctx = threading.local()


@contextlib.contextmanager
def useNode(node):
    """在 with 块内把 git 命令发到指定执行点（线程内生效）。

    调用方持有 project 的地方包一层：凡是在这个线程里跑的 workitem_git.run
    都会走对应通道。默认 local，行为与以前一致。
    """
    prev = getattr(_ctx, 'node', 'local')
    _ctx.node = str(node or 'local').strip() or 'local'
    try:
        yield _ctx.node
    finally:
        _ctx.node = prev


def currentNode():
    return getattr(_ctx, 'node', 'local')


def _runOnNode(node, repo, args, timeout, check):
    """远端执行点：`git -C <repo> ...` 交给 modules.node_exec（SSH 通道）。

    参数经 node_exec 逐个 shlex.quote；退出码与输出语义和本机一致。
    """
    from modules import node_exec
    try:
        code, out = node_exec.git(node, repo, args, timeout)
    except RuntimeError as e:
        raise GitError(args, 'node', str(e)) from None
    if check and (code != 0 or code == 'timeout'):
        raise GitError(args, code, out)
    return code, out


def run(repo, args, timeout=DEFAULT_TIMEOUT, check=True):
    """在 repo 里跑一条 git 命令，返回 (exit, out)。check=True 时非零抛
    GitError（调用方多数场景失败即止损，少数场景自己看 exit）。"""
    node = currentNode()
    if node != 'local':
        return _runOnNode(node, repo, args, timeout, check)
    try:
        proc = subprocess.run(['git'] + [str(a) for a in args], cwd=repo,
                              capture_output=True, text=True,
                              encoding='utf-8', errors='replace',
                              timeout=timeout, creationflags=CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or '') if isinstance(e.stdout, str) else '') \
            + ((e.stderr or '') if isinstance(e.stderr, str) else '')
        raise GitError(args, 'timeout', out[-MAX_OUT:]) from None
    except OSError as e:
        raise GitError(args, 'oserror', str(e)) from None
    out = ((proc.stdout or '') + (proc.stderr or ''))[-MAX_OUT:]
    if check and proc.returncode != 0:
        raise GitError(args, proc.returncode, out)
    return proc.returncode, out


def head(path):
    """路径（仓库/worktree）当前 HEAD 的完整 commit；失败返回 ''。"""
    try:
        code, out = run(path, ['rev-parse', 'HEAD'])
    except GitError:
        return ''
    return out.strip().splitlines()[0] if out.strip() else ''


def branchExists(repo, branch):
    code, _out = run(repo, ['rev-parse', '--verify', '--quiet',
                            'refs/heads/%s' % branch], check=False)
    return code == 0


def _dirExists(worktree):
    """目录是否存在——按执行点判断。hub 上 isdir 远端路径永远 False
    （反馈 760c9b7e：清理因此被整个跳过）。"""
    node = currentNode()
    if node == 'local':
        return os.path.isdir(worktree)
    from modules import node_exec
    code, _out = node_exec.run(node, 'test -d %s' % shlex.quote(worktree), 15)
    return code == 0


def _removeDir(worktree):
    node = currentNode()
    if node == 'local':
        shutil.rmtree(worktree, ignore_errors=True)
        return
    from modules import node_exec
    node_exec.run(node, 'rm -rf %s' % shlex.quote(worktree), 60)


def _clearWorktree(repo, worktree):
    """清掉已存在的 worktree（注册与目录），供 add 前调用。

    remove --force 处理已注册的；prune 清失联注册；目录还在（未注册的
    孤儿目录，git add 仍报 already exists）按执行点删掉。
    """
    if not worktree:
        return
    run(repo, ['worktree', 'remove', '--force', worktree], check=False)
    run(repo, ['worktree', 'prune'], check=False)
    if _dirExists(worktree):
        _removeDir(worktree)


def worktreeAdd(repo, worktree, branch, base):
    """建 worktree 与分支：git worktree add <worktree> -b <branch> <base>。

    分支已存在（上次崩在这之后）先删再建——幂等，供重试路径调用。
    """
    if branchExists(repo, branch):
        run(repo, ['branch', '-D', branch])
    _clearWorktree(repo, worktree)
    run(repo, ['worktree', 'add', worktree, '-b', branch, base])
    return head(worktree)


def worktreeAddDetached(repo, worktree, commit):
    """独立验收 worktree：--detach 到交付的 commit（规格 §2）。"""
    _clearWorktree(repo, worktree)
    run(repo, ['worktree', 'add', '--detach', worktree, commit])
    return head(worktree)


def checkoutDetached(worktree, commit):
    """把已有 worktree 切到另一个 commit（返工后再验收：复用同一 worktree）。"""
    run(worktree, ['checkout', '--detach', commit])
    return head(worktree)


def worktreeRemove(repo, worktree):
    """收尾拆 worktree（分支留着——集成/回溯还要用）。"""
    try:
        _clearWorktree(repo, worktree)
    except GitError as e:
        log.info('worktree remove skipped %s: %s', worktree, e)


def indexDirty(worktree):
    """暂存区是否有改动（实施交付前闸门，反馈 e42169d5）。"""
    code, _out = run(worktree, ['diff', '--cached', '--quiet'], check=False)
    return code != 0


def dirtyFiles(worktree):
    """工作树里所有未提交路径：已暂存、未暂存与未跟踪文件。

    交付闸门不能只看暂存区：实施方可能提交了基线 commit，却把真实改动留在
    工作树（反馈 a2fb4426）。这里 fail-closed——任一 status 命令失败就抛，
    不让“读不到脏状态”被当成“干净”。
    """
    paths = set()
    commands = (
        ['diff', '--name-only', '--no-renames', '-z'],
        ['diff', '--cached', '--name-only', '--no-renames', '-z'],
        ['ls-files', '--others', '--exclude-standard', '-z'],
    )
    for args in commands:
        code, out = run(worktree, args, check=False)
        if code != 0:
            raise GitError(args, code, out)
        for raw in out.split('\0'):
            path = raw.strip().replace('\\', '/')
            if path:
                paths.add(path)
    return sorted(paths)


def mergeMain(worktree, mainBranch):
    """验收前同步（§2b）：在工作项 worktree 里 git merge <mainBranch>。

    返回 (ok, conflict)。冲突不算错误——调用方走"发回实施任务解决"。
    """
    code, out = run(worktree, ['merge', mainBranch, '--no-edit'], check=False)
    if code == 0:
        return True, ''
    conflict = '<<<<<<<' in out or 'CONFLICT' in out \
        or 'Automatic merge failed' in out
    if conflict:
        run(worktree, ['merge', '--abort'], check=False)
        return False, out[-4000:]
    raise GitError(['merge', mainBranch], code, out)


def mergeNoCommit(repo, branch):
    """集成第一步：主仓 git merge --no-ff --no-commit <branch>。

    返回 (ok, out)：ok=False 且 out 含冲突标记 → 走"同步"路径（§2b）；
    其它失败由调用方按返工处理。
    """
    code, out = run(repo, ['merge', '--no-ff', '--no-commit', branch],
                    check=False)
    return code == 0, out


def mergeAbort(repo):
    run(repo, ['merge', '--abort'], check=False)


def mergeHead(repo):
    """当前未完成合并的 MERGE_HEAD；没有则返回空串。"""
    code, out = run(repo, ['rev-parse', '-q', '--verify', 'MERGE_HEAD'],
                    check=False)
    return out.strip().splitlines()[0] if code == 0 and out.strip() else ''


def cleanupStaleMerge(repo, branch):
    """仅清理由本工作项分支发起的残留集成合并。

    返回 (ok, detail)。没有 MERGE_HEAD = 无需清理；MERGE_HEAD 不是 branch
    的祖先 = 可能是用户正在进行的合并，fail-closed，绝不擅自 abort。
    """
    stale = mergeHead(repo)
    if not stale:
        return True, ''
    if not branchExists(repo, branch) or not isAncestor(repo, stale, branch):
        return False, ('主仓有未完成合并 %s，但它不属于工作项分支 %s，'
                       '平台不自动 abort，请主管核对。' % (stale[:12], branch))
    mergeAbort(repo)
    return True, '已自动清理残留集成合并 %s（分支 %s）' % (stale[:12], branch)


def commitMerge(repo, message):
    """提交合并（--no-edit 之外显式给信息，便于回溯到工作项）。"""
    run(repo, ['commit', '--no-edit', '-m', message])
    return head(repo)


def mergeBase(repo, refA, refB):
    code, out = run(repo, ['merge-base', refA, refB], check=False)
    if code != 0:
        return ''
    return out.strip().splitlines()[0] if out.strip() else ''


def diffFiles(worktree, base):
    """base..HEAD 改动的文件清单（footprint 校正用，§2b）。"""
    code, out = run(worktree, ['diff', '--name-only', '%s..HEAD' % base],
                    check=False)
    if code != 0:
        return []
    return [ln.strip().replace('\\', '/') for ln in out.splitlines()
            if ln.strip()]


def isAncestor(repo, maybeAncestor, descendant):
    code, _out = run(repo, ['merge-base', '--is-ancestor', maybeAncestor,
                            descendant], check=False)
    return code == 0
