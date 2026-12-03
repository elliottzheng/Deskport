# -*- coding: utf-8 -*-
"""反馈 7d8c0349：返工后不得用旧提交重复验收/集成。"""
import test_workitem_rework as rework
from modules import workitem_flow, workitem_git, workitem_integrate
from modules import workitem_setup, workitem_state, workitem_store

env = rework.env
newWorkitem = rework.newWorkitem


def test_same_impl_commit_stays_implementing(env, monkeypatch):
    wid = newWorkitem(env)
    wi = workitem_store.repo.get(wid)
    commit = workitem_git.head(wi['worktree'])
    wi['lastImplCommit'] = commit
    wi['state'] = workitem_state.IMPLEMENTING
    workitem_store.repo.save()
    task = env.repo.get(wi['implTask'])
    task['result'] = {'commit': commit, 'questions': []}
    task['resultCount'] = 1
    env.repo.save()
    verified = []
    monkeypatch.setattr(workitem_setup, '_ensureVerify',
                        lambda *a, **k: verified.append((a, k)))
    workitem_flow.processImplResult(wi, task)
    assert wi['state'] == workitem_state.IMPLEMENTING
    assert not verified
    assert any('不会重复验收/集成' in text for _tid, text, _by in env.stub.messages)


def test_same_failed_verdict_target_goes_to_judgment(env, monkeypatch):
    wid = newWorkitem(env)
    wi = workitem_store.repo.get(wid)
    commit = workitem_git.head(wi['worktree'])
    wi['state'] = workitem_state.VERIFYING
    wi['lastImplCommit'] = commit
    wi['integration']['failedCommit'] = commit
    wi['integration']['failureStep'] = 'gates'
    wi['verifyTasks'] = ['verify1']
    wi['verifyMeta'] = {'verify1': {'target': commit, 'base': commit}}
    workitem_store.repo.save()
    task = {'id': 'verify1', 'status': 'waiting', 'expects': 'verify',
            'resultCount': 1,
            'result': {'verdict': 'pass', 'target': commit, 'summary': 'same'}}
    started = []
    monkeypatch.setattr(workitem_integrate, 'start',
                        lambda *a, **k: started.append((a, k)))
    workitem_flow.processVerdict(wi, task)
    assert wi['state'] == workitem_state.NEEDS_JUDGMENT
    assert '不自动重复集成' in wi['judgmentReason']
    assert not started
