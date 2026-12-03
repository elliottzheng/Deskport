# -*- coding: utf-8 -*-
"""continue/revive verify 必须以当前分支 tip 为验收目标。"""
import os

from modules import workitem_actions, workitem_git, workitem_setup
from modules import workitem_state, workitem_store
from test_workitem_rework import env, newWorkitem


def _newTip(env, wid):
    wi = workitem_store.repo.get(wid)
    worktree = wi['worktree']
    with open(os.path.join(worktree, 'tip.py'), 'w', encoding='utf-8') as f:
        f.write('x = 1\n')
    workitem_git.run(worktree, ['add', '-A'])
    workitem_git.run(worktree, ['commit', '-m', 'new tip'])
    return wi, workitem_git.head(worktree)


def test_revive_verify_uses_branch_tip_not_stale_metadata(env, monkeypatch):
    wid = newWorkitem(env)
    wi, tip = _newTip(env, wid)
    wi['lastImplCommit'] = 'oldcommit'
    wi['verifyMeta'] = {'verify1': {'target': 'oldcommit', 'base': 'oldbase'}}
    workitem_store.repo.save()
    calls = []
    monkeypatch.setattr(workitem_setup, '_ensureVerify',
                        lambda *a, **k: calls.append((a, k)))
    task = {'id': 'verify1', 'status': 'closed', 'sessionId': '',
            'kimiSessionId': ''}
    assert workitem_actions._revive(wi, task, '主管说明', '测试', kind='verify')
    assert calls and calls[0][0][2] == tip
    assert wi['lastImplCommit'] == tip
    assert wi['verifyMeta']['verify1']['target'] == tip
    assert calls[0][1]['extra'] == '主管说明'


def test_decide_continue_verify_retargets_branch_tip(env, monkeypatch):
    wid = newWorkitem(env)
    wi, tip = _newTip(env, wid)
    wi['state'] = workitem_state.NEEDS_JUDGMENT
    wi['judgmentFrom'] = workitem_state.VERIFYING
    wi['lastImplCommit'] = 'oldcommit'
    wi['verifyTasks'] = ['verify1']
    workitem_store.repo.save()
    env.repo.put({'id': 'verify1', 'status': 'closed', 'expects': 'verify',
                  'sessionId': '', 'kimiSessionId': ''})
    calls = []
    monkeypatch.setattr(workitem_setup, '_ensureVerify',
                        lambda *a, **k: calls.append((a, k)))
    payload, code = workitem_actions.decide(wid, 'continue', '重新验收', 'verify')
    assert code == 200, payload
    assert calls and calls[0][0][2] == tip
    assert workitem_store.repo.get(wid)['lastImplCommit'] == tip
    assert calls[0][1]['extra'] == '重新验收'
