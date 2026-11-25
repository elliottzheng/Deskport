# -*- coding: utf-8 -*-
"""M6 审批保真（反馈 df10ea49 / 3dff6e42）。

df10ea49：permission_request 事件的 args 只剩 "{"（流式残片），命令原文丢失、
denyCommands 永不命中。两段修：审批解析按 callId（含认领最近一次调用）回查
完整快照；后到的完整参数回填已落卡的审批事件 + perm 记账（带 jsonl 补丁行，
重启后 /event/<seq> 还原）。
3dff6e42：审批事件带 rule 与 allowlist 命中模式，漏斗生效与否可观测。
"""
import hashlib
import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import task_events
from modules import task_permission_args
from modules import tasks_store as store
from modules import tasks_api
from modules import tasks_runner as runner
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'p' * 24
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
H = {'X-Agent-Token': TOKEN}

CMD = 'echo hi'
KILL_CMD = 'taskkill' + ' /IM ' + 'chrome.exe'   # L5 按名字杀进程样例


def _content(text):
    return [{'type': 'content', 'content': {'type': 'text', 'text': text}}]


# 真实流式形状：tool_call 首帧 content 就是 "{"（残片），完整快照随后到
SHARD_CALL = {'sessionUpdate': 'tool_call', 'toolCallId': 'call-1',
              'title': 'Bash', 'kind': 'execute', 'status': 'pending',
              'content': _content('{')}
STREAM_FULL = {'sessionUpdate': 'tool_call_update', 'toolCallId': 'call-1',
               'status': 'in_progress',
               'content': _content('{"command": "%s"}' % CMD)}


def permParams(callId='call-1', rawInput=None):
    toolCall = {'toolCallId': callId, 'title': 'Bash', 'content': _content('')}
    if rawInput is not None:
        toolCall['rawInput'] = rawInput
    return {'sessionId': 'sess_x', 'toolCall': toolCall,
            'options': [{'optionId': 'opt-allow', 'name': 'Allow once',
                         'kind': 'allow_once'},
                        {'optionId': 'opt-reject', 'name': 'Reject',
                         'kind': 'reject_once'}]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(configMod, 'getAgentTokens',
                        lambda: [{'id': 't1', 'name': '测试智能体',
                                  'tokenHash': TOKEN_HASH}])
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: None)
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'root'))
    monkeypatch.setattr(tasks_api.runner, '_startTask', lambda t, m: None)
    import modules.agent_nodes as nodesMod
    monkeypatch.setattr(nodesMod, '_healthModels',
                        {'at': 0.0, 'data': {}})
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), repo=repo, tmp=tmp_path)


def create(env, policy):
    return env.client.post('/api/tasks', headers=H,
                           data=json.dumps({'prompt': 'x', 'policy': policy}),
                           content_type='application/json'
                           ).get_json()['task']['id']


def adopt(env, tid):
    with env.repo.lock:
        task = env.repo.get(tid)
    agent = {'perm': None, 'permDecision': None, 'permEvent': threading.Event()}
    return task, agent


def approveSoon(agent, optionId):
    def run():
        deadline = time.time() + 3
        while time.time() < deadline:
            if agent.get('perm'):
                agent['permDecision']['value'] = optionId
                agent['permEvent'].set()
                return
            time.sleep(0.02)
    threading.Thread(target=run, daemon=True).start()


def _pendingEvent(task):
    return [e for e in task['events']
            if e['type'] == 'permission_request'][0]


# ---------------------------------------------------------------- df10ea49

def test_permission_without_callid_resolves_full_command(env):
    """df10ea49 形状：审批不带 toolCallId、首帧参数是残片 "{"——按认领的
    最近一次调用回查流式完整快照，命令原文不再只剩一个 "{"。"""
    from modules.tasks_runner import _handleAcpPermission, _handleAcpUpdate
    tid = create(env, {'allowCommands': [r'^echo\b'], 'default': 'ask',
                       'timeoutSec': 1})
    task, agent = adopt(env, tid)
    _handleAcpUpdate(task, dict(SHARD_CALL))
    _handleAcpUpdate(task, dict(STREAM_FULL))
    # 审批请求不带 toolCallId（ACP 规范里该字段可选）
    assert _handleAcpPermission(task, agent, permParams(callId=''),
                                'req-1') == 'opt-allow'
    types = [e['type'] for e in task['events']]
    assert 'auto_approved' in types and 'permission_request' not in types


def test_pending_event_carries_full_command_not_shard(env):
    """同一形状下 policy 判不了要挂起时，审批事件的 args 是完整命令对象。"""
    from modules.tasks_runner import _handleAcpPermission, _handleAcpUpdate
    tid = create(env, {'default': 'ask', 'timeoutSec': 5})
    task, agent = adopt(env, tid)
    _handleAcpUpdate(task, dict(SHARD_CALL))
    _handleAcpUpdate(task, dict(STREAM_FULL))
    approveSoon(agent, 'opt-allow')
    assert _handleAcpPermission(task, agent, permParams(callId=''),
                                'req-2') == 'opt-allow'
    assert _pendingEvent(task)['args'] == {'command': CMD}


def test_late_args_backfill_pending_event(env):
    """完整参数晚于审批请求才到：回填事件，命令原文不停在残片；jsonl 补丁
    行让重启后 /event/<seq> 也能还原。"""
    from modules.tasks_runner import _handleAcpPermission, _handleAcpUpdate
    tid = create(env, {'default': 'ask', 'timeoutSec': 5})
    task, agent = adopt(env, tid)
    _handleAcpUpdate(task, dict(SHARD_CALL))       # 只有残片，没有完整快照
    approveSoon(agent, 'opt-allow')
    assert _handleAcpPermission(task, agent, permParams('call-1'),
                                'req-3') == 'opt-allow'
    ev = _pendingEvent(task)
    assert ev['args'] == '{', ev['args']          # 到不齐：如实停残片
    # 完整参数随后到（真实形状：tool_call_update 晚于 request_permission）
    _handleAcpUpdate(task, dict(STREAM_FULL))
    assert ev['args'] == {'command': CMD}, '事件 args 应回填完整命令'
    restored = task_events.eventBySeq(store.repo.log_path(task), ev['seq'])
    assert restored['args'] == {'command': CMD}


def test_backfill_patches_perm_record_while_pending(env):
    """审批仍挂起时回填：/wait 的 pending.args 同步拿到完整命令。"""
    task = {'id': 't-perm', 'title': '审批', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'running',
            'workspace': str(env.tmp / 'root'), 'node': 'local'}
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    agent = {'queue': queue.Queue(),
             'perm': {'requestId': 'r1', 'callId': 'call-9', 'args': '{'},
             'permDecision': None, 'permEvent': threading.Event()}
    env.repo.setAgent(task['id'], agent)
    ev = store.repo.append_event(task, 'permission_request', requestId='r1',
                                 callId='call-9', args='{', options=[])
    task_permission_args.backfillLateArgs(
        task, 'call-9', '{"command": "curl http://x"}')
    assert ev['args'] == {'command': 'curl http://x'}
    assert agent['perm']['args'] == {'command': 'curl http://x'}


def test_incomplete_late_args_do_not_backfill(env):
    """半截 JSON 不补（同 _needsBackfill 口径）：盖过去只会卡在半截参数上。"""
    task = {'id': 't-perm2', 'title': '审批', 'prompt': 'p', 'seq': 0,
            'events': [], 'status': 'running',
            'workspace': str(env.tmp / 'root'), 'node': 'local'}
    with env.repo.lock:
        env.repo.tasks[task['id']] = task
    ev = store.repo.append_event(task, 'permission_request', requestId='r1',
                                 callId='call-8', args='{', options=[])
    task_permission_args.backfillLateArgs(task, 'call-8', '{"command": ')
    assert ev['args'] == '{'


# ---------------------------------------------------------------- 3dff6e42

def test_permission_event_carries_rule_and_allowlist(env):
    """审批事件带 rule（为何挂起）与 allowlist（白名单命中了哪些模式）：
    白名单命中却仍挂起 = 被别的规则拦的，主管看得出漏斗生没生效。"""
    from modules.tasks_runner import _handleAcpPermission, _handleAcpUpdate
    tid = create(env, {'allowCommands': [r'^echo\b'], 'default': 'ask',
                       'timeoutSec': 5})
    task, agent = adopt(env, tid)
    _handleAcpUpdate(task, dict(SHARD_CALL))
    # 只有第一段命中白名单，第二段不在——整条不自动放行，挂起等人工
    partial = dict(STREAM_FULL, toolCallId='call-1',
                   content=_content('{"command": "echo hi && '
                                    'rm -rf /tmp/x"}'))
    _handleAcpUpdate(task, partial)
    approveSoon(agent, 'opt-allow')
    assert _handleAcpPermission(task, agent, permParams(), 'req-4') == 'opt-allow'
    ev = _pendingEvent(task)
    assert ev['rule'] == 'default'
    assert ev['allowlist'] == [r'^echo\b'], '白名单命中可观测'


def test_allowlist_empty_when_no_policy(env):
    """无 policy：rule=default、allowlist 空表（漏斗没配也要看得见）。"""
    from modules.tasks_runner import _handleAcpPermission
    tid = create(env, None)
    task, agent = adopt(env, tid)
    approveSoon(agent, 'opt-allow')
    assert _handleAcpPermission(task, agent, permParams(), 'req-5') == 'opt-allow'
    ev = _pendingEvent(task)
    assert ev['rule'] == 'default' and ev['allowlist'] == []


def test_kill_by_name_rule_visible_without_policy(env):
    """L5 按名字杀进程：无 policy 也带 rule=danger:kill-by-name。"""
    from modules.tasks_runner import _handleAcpPermission
    tid = create(env, None)
    task, agent = adopt(env, tid)
    approveSoon(agent, 'opt-allow')
    params = permParams()
    params['toolCall']['rawInput'] = {'command': KILL_CMD}
    assert _handleAcpPermission(task, agent, params, 'req-6') == 'opt-allow'
    assert _pendingEvent(task)['rule'] == 'danger:kill-by-name'
