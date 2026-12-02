# -*- coding: utf-8 -*-
"""集成作业的两个新分支（2026-11-30 反馈）：

  - 00c871b0：门禁/测试超时（被杀 ≠ 代码红）→ outcome=timeout，流水线转
    needs_judgment 且不消耗返工次数；旧行为是无条件 rework 并自动派实施。
  - f9f05963：验收 worktree 目录还在但 git 不认它（反斜杠时代的残留/崩坏的
    注册）→ 走 add 的幂等恢复（remove --force + prune + add），不再让
    checkout 撞「already exists」把二次验收堵死。

桩：workitem_git 的 run 与 os.path.isdir 由测试摆布；不起真 git。
"""
import json
import os
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import workitem_git, workitem_integrate, workitem_pipeline
from modules import workitem_projects, workitem_state, workitem_store
from modules import task_result, tasks_store as store
from modules.tasks_store import TaskRepository
from modules import (leads_store, workitem_actions, workitem_setup,
                    workitem_watch)
from test_workitem_engine import (IMPL_MODEL, VERIFY_MODEL, Stub, makeRepo)

PASSWORD = 'pw-123456'


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfgfile = tmp_path / 'config.json'
    cfgfile.write_text(json.dumps({'password': PASSWORD}), encoding='utf-8')
    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfgfile))
    monkeypatch.setattr(configMod, 'statePath',
                        lambda name: str(tmp_path / 'state' / name))
    (tmp_path / 'state').mkdir()
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    repo = TaskRepository(str(tmp_path / 'state' / 'tasks.json'),
                          str(tmp_path / 'state' / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(workitem_store, 'repo',
                        workitem_store.WorkitemRepository(
                            str(tmp_path / 'state' / 'workitems.json')))
    monkeypatch.setattr(workitem_projects, 'repo',
                        workitem_projects.ProjectRepository(
                            str(tmp_path / 'state' / 'projects.json')))
    from app import create_app
    _app, _sock = create_app(pluginRoots=[],
                             pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(tmp=tmp_path, repo=repo, app=_app,
                           monkeypatch=monkeypatch)


def _project(tmp_path, gatesCmd='echo gates', testCmd='echo tests'):
    """真临时 git 仓库 + 指向它的项目（与 test_workitem_engine.makeRepo 同源）。"""
    from test_workitem_engine import makeRepo
    makeRepo(tmp_path, gatesCmd, testCmd, None) if False else None
    return _realProject(tmp_path, gatesCmd, testCmd)


def _realProject(tmp_path, gatesCmd, testCmd):
    import subprocess
    repo = tmp_path / 'repo'
    repo.mkdir(exist_ok=True)
    if not (repo / '.git').exists():
        for args in (['init', '-b', 'main'], ['config', 'user.email', 't@t'],
                     ['config', 'user.name', 't']):
            subprocess.run(['git'] + args, cwd=repo, check=True,
                           capture_output=True)
        (repo / 'README.md').write_text('base\n', encoding='utf-8')
        for args in (['add', '-A'], ['commit', '-m', 'base']):
            subprocess.run(['git'] + args, cwd=repo, check=True,
                           capture_output=True)
    clean, errors = workitem_projects.validate({
        'id': 'p1', 'name': 'x', 'repoPath': str(repo),
        'worktreeRoot': str(tmp_path / 'wt'), 'mainBranch': 'main',
        'gatesCmd': gatesCmd, 'testCmd': testCmd})
    assert errors == {}, errors
    workitem_projects.repo.put(clean)
    return clean


# ---------------------------------------------------------------- 门禁超时

def test_gate_timeout_goes_to_judgment_not_rework(env, monkeypatch):
    """门禁超时（ Terminated/被杀）≠ 代码红：转判断、不计返工。"""
    project = _project(env.tmp)
    project['gateTimeoutSec'] = 1500
    wi = workitem_store.repo.create({
        'id': 'wi-a1b2c3', 'projectId': 'p1', 'title': '超时', 'specText': 'x',
        'branch': 'wi/wi-to1', 'worktree': str(env.tmp / 'wt' / 'wi-to1'),
        'implModel': 'm1', 'verifyModel': 'm2', 'maxAttempts': 2,
        'footprint': ['*.py']})
    wi['state'] = workitem_state.INTEGRATING
    workitem_store.repo.save()
    # 桩：merge 成功；gates 这一步返回 timeout
    monkeypatch.setattr(workitem_git, 'mergeNoCommit',
                        lambda repo, branch: (True, ''))
    monkeypatch.setattr(workitem_git, 'mergeAbort', lambda repo: None)
    timeouts = []
    def fakeStep(wid, name, cmd, cwd, timeout, tmp, project=None):
        timeouts.append(timeout)
        return 'timeout', 'Terminated'
    monkeypatch.setattr(workitem_integrate, '_step', fakeStep)
    done = []
    workitem_integrate.start(wi['id'], project, wi['branch'],
                             lambda wid, outcome, detail: done.append(
                                 (outcome, detail)))
    deadline = time.monotonic() + 10
    while not done and time.monotonic() < deadline:
        time.sleep(0.05)
    assert done and done[0][0] == 'timeout'
    assert timeouts == [1500]
    # 流水线：转判断，attempt 不动
    before = workitem_store.repo.get(wi['id']).get('attempt')
    workitem_pipeline.integrationDone(wi['id'], 'timeout', {'step': 'gates'})
    after = workitem_store.repo.get(wi['id'])
    assert after['state'] == workitem_state.NEEDS_JUDGMENT
    assert '超时' in (after.get('judgmentReason') or '')
    assert after.get('attempt') == before, '超时不消耗返工次数'


# ---------------------------------------------------------------- 验收 worktree 恢复

def test_verify_worktree_stale_dir_is_rebuilt(env, monkeypatch):
    """目录在但 git 不认（残留注册）：worktreeAddDetached 的幂等恢复兜底。"""
    from modules import workitem_setup
    project = _project(env.tmp)
    stale = env.tmp / 'wt' / 'wi-d4e5f6.verify'
    os.makedirs(stale, exist_ok=True)
    (stale / 'junk.txt').write_text('残留', encoding='utf-8')
    calls = []

    def fakeRun(cwd, args, check=True, timeout=120):
        calls.append((str(cwd), list(args)))
        if args[:2] == ['rev-parse', '--git-dir']:
            return 1, ''
        if args[:1] == ['rev-parse']:
            return 0, 'abc1234\n'
        return 0, ''

    monkeypatch.setattr(workitem_git, 'run', fakeRun)
    # checkout 在非 worktree 目录里必失败 → 应回落到 add 的幂等恢复
    # （stale 目录真实存在于磁盘，isdir 无需打桩）
    def boomCheckout(worktree, commit):
        raise workitem_git.GitError(['checkout'], 128, 'not a git repository')

    monkeypatch.setattr(workitem_git, 'checkoutDetached', boomCheckout)
    added = {}
    monkeypatch.setattr(workitem_git, 'worktreeAddDetached',
                        lambda repo, worktree, commit: added.update(
                            repo=repo, worktree=worktree, commit=commit)
                        or 'abc1234')
    # 只验 worktree 恢复：验收任务创建桩掉（真链路要过本机 cwd 校验，
    # 与本例无关——engine 的 Stub 同样桩掉 createTaskResponse）
    env.monkeypatch.setattr(workitem_setup, '_createVerifyTask',
                            lambda wi, project, target, base, **kw: 'v-fake')
    wi = workitem_store.repo.create({
        'id': 'wi-d4e5f6', 'projectId': 'p1', 'title': '恢复', 'specText': 'x',
        'branch': 'wi/wi-x', 'worktree': str(env.tmp / 'wt' / 'wi-d4e5f6'),
        'implModel': 'm1', 'verifyModel': 'm2', 'maxAttempts': 2,
        'footprint': ['*.py']})
    wi['state'] = workitem_state.IMPLEMENTING   # 验收发生在实施之后
    workitem_store.repo.save()
    workitem_setup._ensureVerify(wi, project, 'abc1234', 'base1')
    assert added.get('worktree') == str(stale), ' stale 目录应走 add 恢复'
    assert wi.get('state') != workitem_state.NEEDS_JUDGMENT, \
        '恢复成功不该转判断（last history: %s）' % (wi.get('history') or [])[-1:]


def test_integrating_task_ended_goes_to_judgment(env, monkeypatch):
    """反馈 446a91fe：集成阶段新派的实施任务终态 → needs_judgment。

    同步冲突返工 / 主管 continue 接回都会在 integrating 里换上新实施任务；
    它 failed/closed 时集成作业线程不会回头救，工作项永远停在 integrating、
    主管 decide 全 409。历史 impl 任务（本来就是终态）不能触发这条。
    """
    stub = Stub(env)
    stub.install(monkeypatch)
    makeRepo(env.tmp, 'echo ok', 'echo ok', monkeypatch)
    payload, _code = workitem_setup.create({
        'projectId': 'p1', 'title': '集成中救援', 'specText': 'x',
        'implModel': IMPL_MODEL, 'verifyModel': VERIFY_MODEL,
        'footprint': ['*.py']})
    wid = payload['workItem']['id']
    wi = workitem_store.repo.get(wid)
    old = wi['implTask']
    # 模拟进入集成态 + 本阶段新派的任务（换指针时打标记）
    with env.repo.lock:
        t = env.repo.get(old)
        t['status'] = 'closed'
        env.repo.save()
    workitem_state.transition(wi, workitem_state.VERIFYING, '去验收')
    workitem_state.transition(wi, workitem_state.INTEGRATING, '主管决定直接集成')
    assert workitem_store.repo.get(wid).get('integrateImplTask') is None
    wi = workitem_store.repo.get(wid)
    assert workitem_actions.handoff(wi, '同步冲突返工') is True
    wi = workitem_store.repo.get(wid)
    new = wi['implTask']
    assert new != old and wi['integrateImplTask'] == new
    # 新任务 failed：巡检转判断（不再卡 integrating）
    with env.repo.lock:
        t = env.repo.get(new)
        t['status'] = 'failed'
        t['error'] = '远端会话创建失败(400)：会话加载超时'
        env.repo.save()
    workitem_watch.sweep()
    wi = workitem_store.repo.get(wid)
    assert wi['state'] == workitem_state.NEEDS_JUDGMENT
    assert wi['judgmentFrom'] == workitem_state.INTEGRATING
    assert 'failed' in (wi.get('judgmentReason') or '')
    workitem_actions.decide(wid, 'cancel')


def test_integrating_impl_result_resumes_flow(env, monkeypatch):
    """反馈 3bf99b22：集成阶段冲突解决并交付结果 → 回流到实施流。

    旧行为没人消费：工作项干停 integrating、lastImplCommit 不更新、不重新
    集成、decide 全 409（wi-bf9f4d 冲突已解决 40 分钟无进展）。
    """
    stub = Stub(env)
    stub.install(monkeypatch)
    project = _project(env.tmp)
    payload, _code = workitem_setup.create({
        'projectId': 'p1', 'title': '冲突已解决', 'specText': 'x',
        'implModel': IMPL_MODEL, 'verifyModel': VERIFY_MODEL,
        'footprint': ['*.py']})
    wid = payload['workItem']['id']
    wi = workitem_store.repo.get(wid)
    old = wi['implTask']
    with env.repo.lock:
        t = env.repo.get(old)
        t['status'] = 'closed'
        env.repo.save()
    workitem_state.transition(wi, workitem_state.VERIFYING, '去验收')
    workitem_state.transition(wi, workitem_state.INTEGRATING, '主管决定直接集成')
    wi = workitem_store.repo.get(wid)
    assert workitem_actions.handoff(wi, '同步冲突返工') is True
    wi = workitem_store.repo.get(wid)
    new = wi['implTask']
    assert wi['integrateImplTask'] == new
    # 冲突解决并交付（主管代交也算交付：结果在卡上）
    worktree = wi['worktree']
    with open(os.path.join(worktree, 'b.py'), 'w', encoding='utf-8') as f:
        f.write('b = 1\n')
    workitem_git.run(worktree, ['add', '-A'])
    workitem_git.run(worktree, ['commit', '-m', 'conflict resolved'])
    task = env.repo.get(new)
    payload2, code = task_result.submit(task, {
        'summary': '冲突已解决', 'commit': workitem_git.head(worktree),
        'branch': wi['branch'],
        'tests': {'passed': 1, 'failed': 0, 'skipped': 0}}, via='test')
    assert code == 200, payload2
    # 巡检第一拍：回 implementing；第二拍：消化结果（建验收任务）
    workitem_watch.sweep()
    wi = workitem_store.repo.get(wid)
    assert wi['state'] != workitem_state.INTEGRATING, '交付后不能干停集成态'
    workitem_watch.sweep()
    wi = workitem_store.repo.get(wid)
    assert wi.get('lastImplCommit'), '结果应被消化（lastImplCommit 更新）'
    assert wi.get('verifyTasks'), '应进入验收'
    workitem_actions.decide(wid, 'cancel')


def test_handoff_closes_failed_predecessor(env, monkeypatch):
    """反馈 6e390ebb：自动交接前先关掉前任（哪怕已 failed）释放会话锁。

    旧代码只关没结束的任务——failed 前任的节点会话还持着 kimi 锁，新任务
    接同一 kimiSessionId 立刻撞「会话正被未关闭任务占用：<前任>（failed）」，
    一连串交接全失败，主管只能手动 close。
    """
    stub = Stub(env)
    stub.install(monkeypatch)
    project = _project(env.tmp)
    payload, _code = workitem_setup.create({
        'projectId': 'p1', 'title': '交接放锁', 'specText': 'x',
        'implModel': IMPL_MODEL, 'verifyModel': VERIFY_MODEL,
        'footprint': ['*.py']})
    wid = payload['workItem']['id']
    wi = workitem_store.repo.get(wid)
    old = wi['implTask']
    with env.repo.lock:
        t = env.repo.get(old)
        t['status'] = 'failed'
        t['sessionId'] = 'session_' + 'e' * 32
        t['error'] = '节点会话持续忙 213 秒'
        env.repo.save()
    assert workitem_actions.handoff(wi, '会话忙，交接') is True
    # 前任被关（closed）——节点会话锁随之释放
    with env.repo.lock:
        pred = env.repo.get(old)
    assert pred.get('status') == 'closed', pred.get('status')
    # 新任务建成且不是同一个
    new = workitem_store.repo.get(wid)['implTask']
    assert new and new != old
    workitem_actions.decide(wid, 'cancel')


# ---------------------------------------------------------------- 远端验收 worktree（反馈 760c9b7e）

def test_verify_worktree_reuses_existing_on_remote_node(env, monkeypatch):
    """远端 worktree 已存在：先试 checkout（节点侧执行），不再因 hub 侧
    isdir 对 Linux 路径永远 False 而跳过复用、直接 add 撞 already exists。"""
    from modules import node_exec
    from modules import workitem_setup
    project = _project(env.tmp)
    project['node'] = 'ai-xmyz'
    gitCalls = []

    def fakeGit(node, repo, args, timeout=120):
        gitCalls.append((str(repo), list(args)))
        return 0, 'abc1234\n'

    monkeypatch.setattr(node_exec, 'git', fakeGit)
    monkeypatch.setattr(node_exec, 'writeText',
                        lambda node, path, text: (0, ''))
    monkeypatch.setattr(node_exec, 'appendLine',
                        lambda node, path, line: (0, ''))
    added = []
    monkeypatch.setattr(workitem_git, 'worktreeAddDetached',
                        lambda repo, worktree, commit: added.append(worktree))
    env.monkeypatch.setattr(workitem_setup, '_createVerifyTask',
                            lambda wi, project, target, base, **kw: 'v-fake')
    wi = workitem_store.repo.create({
        'id': 'wi-remot1', 'projectId': 'p1', 'title': '远端复用',
        'specText': 'x', 'branch': 'wi/wi-x', 'worktree': '/wt/wi-remot1',
        'implModel': 'm1', 'verifyModel': 'm2', 'maxAttempts': 2,
        'footprint': ['*.py']})
    wi['state'] = workitem_state.IMPLEMENTING
    workitem_store.repo.save()
    with workitem_git.useNode('ai-xmyz'):
        workitem_setup._ensureVerify(wi, project, 'abc1234', 'base1')
    assert any(a[:2] == ['checkout', '--detach'] for _r, a in gitCalls), gitCalls
    assert not added, 'checkout 成功不该走 add'
    vwt = wi.get('verifyWorktree') or ''
    assert vwt.endswith('wi-remot1.verify'), vwt
    assert any(vwt in (r + ' ' + ' '.join(a))
               for r, a in gitCalls), gitCalls


def test_verify_worktree_add_fallback_clears_on_node(env, monkeypatch):
    """远端 checkout 失败回落到 add：清理（remove/prune/删孤儿目录）必须走
    节点侧命令——hub 侧 isdir 判断对远端路径无效（反馈 760c9b7e 根因）。"""
    from modules import node_exec
    from modules import workitem_setup
    project = _project(env.tmp)
    project['node'] = 'ai-xmyz'
    shellCalls = []
    gitCalls = []

    def fakeGit(node, repo, args, timeout=120):
        gitCalls.append((str(repo), list(args)))
        if args[:2] == ['checkout', '--detach']:
            raise workitem_git.GitError(args, 128, 'not a git repository')
        return 0, 'abc1234' + chr(10)

    def fakeRun(node, command, timeout=30, cwd=''):
        shellCalls.append(command)
        if command.startswith('test -d'):
            return 0, ''        # 节点上目录还在（未注册的孤儿）
        return 0, ''

    monkeypatch.setattr(node_exec, 'git', fakeGit)

    monkeypatch.setattr(node_exec, 'run', fakeRun)
    env.monkeypatch.setattr(workitem_setup, '_createVerifyTask',
                            lambda wi, project, target, base, **kw: 'v-fake')
    wi = workitem_store.repo.create({
        'id': 'wi-remot2', 'projectId': 'p1', 'title': '远端清理',
        'specText': 'x', 'branch': 'wi/wi-x', 'worktree': '/wt/wi-remot2',
        'implModel': 'm1', 'verifyModel': 'm2', 'maxAttempts': 2,
        'footprint': ['*.py']})
    wi['state'] = workitem_state.IMPLEMENTING
    workitem_store.repo.save()
    with workitem_git.useNode('ai-xmyz'):
        workitem_setup._ensureVerify(wi, project, 'abc1234', 'base1')
    vwt = wi.get('verifyWorktree') or ''
    assert vwt.endswith('wi-remot2.verify'), vwt
    # remove/prune/add 全走节点侧 git（经 node_exec.git，不在 shell 记录里）
    assert any(a[:3] == ['worktree', 'remove', '--force']
               and vwt in (r + ' ' + ' '.join(a))
               for r, a in gitCalls), gitCalls
    assert any(a[:2] == ['worktree', 'prune'] for _r, a in gitCalls), gitCalls
    assert any(a[:2] == ['worktree', 'add'] for _r, a in gitCalls), gitCalls
    # 孤儿目录的存在判断与删除走节点侧 shell（路径经 shlex.quote 带引号）
    joined = '\n'.join(shellCalls)
    assert ("test -d '" + vwt + "'") in joined, joined
    assert ("rm -rf '" + vwt + "'") in joined, joined
