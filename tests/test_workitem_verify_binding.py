# -*- coding: utf-8 -*-
"""返工后不得立即验旧提交；验收必须绑定具体 commit（反馈 79e3088e）。

rework 消费旧 result；验方正忙时新 target 进 verifyPending，旧结论先不
处理；pending 清空后按新 target 重验；结论 target 与当前目标不符即作废。
"""
import json
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import workitem_actions, workitem_flow, workitem_git
from modules import workitem_pipeline, workitem_projects, workitem_setup
from modules import workitem_state, workitem_store
from modules import tasks_store as store
from modules.tasks_store import TaskRepository


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / 'config.json'
    cfg.write_text(json.dumps({'password': 'pw'}), encoding='utf-8')
    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfg))
    monkeypatch.setattr(configMod, 'statePath',
                        lambda name: str(tmp_path / 'state' / name))
    (tmp_path / 'state').mkdir()
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    monkeypatch.setattr(store, 'repo', TaskRepository(
        str(tmp_path / 'state' / 'tasks.json'),
        str(tmp_path / 'state' / 'logs')))
    monkeypatch.setattr(workitem_store, 'repo',
                        workitem_store.WorkitemRepository(
                            str(tmp_path / 'state' / 'workitems.json')))
    monkeypatch.setattr(workitem_projects, 'repo',
                        workitem_projects.ProjectRepository(
                            str(tmp_path / 'state' / 'projects.json')))
    return SimpleNamespace(tmp=tmp_path, monkeypatch=monkeypatch,
                           tasks=store.repo)


def _setup(env, state=workitem_state.NEEDS_JUDGMENT):
    from test_worktree_index_guard import _wi
    wi, project = _wi(env)
    impl = {'id': 'impl1', 'status': 'closed', 'resultCount': 1,
            'result': {'commit': 'old1234', 'questions': []}}
    verify = {'id': 'verify1', 'status': 'waiting', 'resultCount': 0}
    env.tasks.put(impl)
    env.tasks.put(verify)
    wi['implTask'] = 'impl1'
    wi['verifyTasks'] = ['verify1']
    wi['verifyMeta'] = {'verify1': {'target': 'old1234', 'base': 'base123'}}
    wi['state'] = state
    workitem_store.repo.save()
    return wi, project, impl, verify


def test_rework_marks_old_result_seen(env):
    wi, _project, impl, _verify = _setup(env)
    env.monkeypatch.setattr(workitem_actions, 'sendToImpl', lambda *a, **k: True)
    payload, code = workitem_actions.decide(wi['id'], 'rework', text='fix it')
    assert code == 200 and payload['ok']
    assert wi['state'] == workitem_state.IMPLEMENTING
    assert (wi.get('resultSeen') or {}).get('impl1') == 1


def test_busy_verify_records_pending_target(env):
    wi, project, _impl, verify = _setup(env, workitem_state.VERIFYING)
    verify['status'] = 'running'
    env.tasks.put(verify)
    env.monkeypatch.setattr(workitem_git, 'checkoutDetached',
                            lambda *a: pytest.fail('验方正忙不该切 worktree'))
    workitem_setup._ensureVerify(wi, project, 'new1234', 'base123')
    assert wi['verifyPending'] == {'taskId': 'verify1',
                                   'target': 'new1234', 'base': 'base123'}


def test_verify_tick_defers_old_verdict_while_pending(env):
    wi, _project, _impl, verify = _setup(env, workitem_state.VERIFYING)
    verify['status'] = 'running'
    verify['resultCount'] = 1
    verify['result'] = {'verdict': 'pass', 'target': 'old1234'}
    env.tasks.put(verify)
    wi['verifyPending'] = {'taskId': 'verify1', 'target': 'new1234',
                           'base': 'base123'}
    workitem_store.repo.save()
    env.monkeypatch.setattr(workitem_flow, 'processVerdict',
                            lambda *a: pytest.fail('旧结论不能先消费'))
    workitem_pipeline._verifyTick(wi)
    assert wi['state'] == workitem_state.VERIFYING
    assert not (wi.get('resultSeen') or {}).get('verify1')


def test_verify_tick_applies_pending_after_verify_ends(env):
    wi, project, _impl, _verify = _setup(env, workitem_state.VERIFYING)
    wi['verifyPending'] = {'taskId': 'verify1', 'target': 'new1234',
                           'base': 'base123'}
    workitem_store.repo.save()
    calls = []
    env.monkeypatch.setattr(workitem_setup, '_ensureVerify',
                            lambda wi, project, target, base:
                            calls.append((target, base)))
    workitem_pipeline._verifyTick(wi)
    assert calls == [('new1234', 'base123')]
    assert 'verifyPending' not in wi


def test_process_verdict_rejects_stale_target(env):
    wi, _project, _impl, verify = _setup(env, workitem_state.VERIFYING)
    wi['verifyMeta']['verify1']['target'] = 'new1234'
    verify['resultCount'] = 1
    verify['result'] = {'verdict': 'pass', 'target': 'old1234'}
    env.tasks.put(verify)
    workitem_flow.processVerdict(wi, verify)
    assert wi['state'] == workitem_state.NEEDS_JUDGMENT
    assert '旧提交' in (wi.get('judgmentReason') or '')


def test_missing_verify_result_attaches_last_text_draft(env):
    """反馈 cb68601c：验收方没 submit 时，把最后自由文本作为草稿附到
    needs_judgment，主管不用去事件流里翻。"""
    wi, _project, _impl, verify = _setup(env, workitem_state.VERIFYING)
    verify['status'] = 'waiting'
    verify['resultNudged'] = True
    verify['events'] = [{'type': 'assistant', 'text': '验收结论草稿：三组退回证明均通过'}]
    env.tasks.put(verify)
    workitem_pipeline._verifyTick(wi)
    assert wi['state'] == workitem_state.NEEDS_JUDGMENT
    assert wi['verifyDraft']['text'] == '验收结论草稿：三组退回证明均通过'
    assert '验收草稿' in (wi.get('judgmentReason') or '')
