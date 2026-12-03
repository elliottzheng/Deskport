# -*- coding: utf-8 -*-
"""实施交付闸门：基线提交与未提交足迹改动不能进入验收（反馈 a2fb4426）。"""
import os

from modules import task_result, workitem_git, workitem_pipeline
from modules import workitem_state, workitem_store

import test_workitem_rework as rework

env = rework.env
newWorkitem = rework.newWorkitem


def _submit(env, wi, commit):
    task = env.repo.get(wi['implTask'])
    payload, code = task_result.submit(task, {
        'summary': '交付回归', 'commit': commit,
        'branch': wi['branch'],
        'tests': {'passed': 1, 'failed': 0, 'skipped': 0}}, via='test')
    assert code == 200, payload


def test_baseline_commit_with_untracked_footprint_goes_to_judgment(env):
    wid = newWorkitem(env, footprint=['*.py'])
    wi = workitem_store.repo.get(wid)
    baseline = workitem_git.head(wi['worktree'])
    with open(os.path.join(wi['worktree'], 'impl.py'), 'w', encoding='utf-8') as f:
        f.write('x = 1\n')
    _submit(env, wi, baseline)
    workitem_pipeline.tick()
    wi = workitem_store.repo.get(wid)
    assert wi['state'] == workitem_state.NEEDS_JUDGMENT
    assert '未提交的足迹改动' in wi['judgmentReason']
    assert 'impl.py' in wi['judgmentReason']
    assert not wi.get('verifyTasks')


def test_baseline_commit_without_changes_goes_to_judgment(env):
    wid = newWorkitem(env, footprint=['*.py'])
    wi = workitem_store.repo.get(wid)
    baseline = workitem_git.head(wi['worktree'])
    _submit(env, wi, baseline)
    workitem_pipeline.tick()
    wi = workitem_store.repo.get(wid)
    assert wi['state'] == workitem_state.NEEDS_JUDGMENT
    assert '基线' in wi['judgmentReason']
    assert not wi.get('verifyTasks')


def test_uncommitted_tracked_footprint_goes_to_judgment(env):
    wid = newWorkitem(env, footprint=['*.py'])
    wi = workitem_store.repo.get(wid)
    path = os.path.join(wi['worktree'], 'impl.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('x = 1\n')
    workitem_git.run(wi['worktree'], ['add', '-A'])
    workitem_git.run(wi['worktree'], ['commit', '-m', 'impl'])
    with open(path, 'w', encoding='utf-8') as f:
        f.write('x = 2\n')
    _submit(env, wi, workitem_git.head(wi['worktree']))
    workitem_pipeline.tick()
    wi = workitem_store.repo.get(wid)
    assert wi['state'] == workitem_state.NEEDS_JUDGMENT
    assert '未提交的足迹改动' in wi['judgmentReason']
    assert not wi.get('verifyTasks')


def test_unrelated_untracked_file_does_not_block_delivery(env):
    wid = newWorkitem(env, footprint=['*.py'])
    wi = workitem_store.repo.get(wid)
    with open(os.path.join(wi['worktree'], 'notes.txt'), 'w', encoding='utf-8') as f:
        f.write('local note\n')
    with open(os.path.join(wi['worktree'], 'impl.py'), 'w', encoding='utf-8') as f:
        f.write('x = 1\n')
    workitem_git.run(wi['worktree'], ['add', 'impl.py'])
    workitem_git.run(wi['worktree'], ['commit', '-m', 'impl'])
    _submit(env, wi, workitem_git.head(wi['worktree']))
    workitem_pipeline.tick()
    wi = workitem_store.repo.get(wid)
    assert wi['state'] == workitem_state.VERIFYING
