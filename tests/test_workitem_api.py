# -*- coding: utf-8 -*-
"""批次 G2 段 3：工作项 API 与项目配置端点（鉴权同任务）。

夹具同 test_worklines：config.statePath 与各仓储指到 tmp，唤醒不起真
kimi；流水线的建任务/投递打桩（桩在 test_workitem_engine），git 用临时真仓库。
覆盖：创建/列表/详情/决策/取消的鉴权（主管只看自己的、网页全看、越权 403）
与项目配置增删改（内置不可删、node 非 local 拒绝）。
"""
import json
import os

import pytest
from types import SimpleNamespace

import config as configMod
from modules import agent_nodes, events as eventsMod, leads_store, model_availability
from modules import task_result, tasks_store as store, tasks_api
from modules import workitem_projects, workitem_state
from modules import workitem_store

from test_workitem_engine import Stub, makeRepo

PASSWORD = 'pw-123456'


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfgfile = tmp_path / 'config.json'
    cfgfile.write_text(json.dumps({'password': PASSWORD}), encoding='utf-8')

    def statePathInTmp(filename):
        target = tmp_path / 'state' / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        return str(target)

    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfgfile))
    monkeypatch.setattr(configMod, 'statePath', statePathInTmp)
    configMod._cache.update(mtime=None, data=None)
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **k: {})
    repo = store.TaskRepository(str(tmp_path / 'state' / 'tasks.json'),
                                str(tmp_path / 'state' / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(store, 'taskRoot', lambda: str(tmp_path / 'taskroot'))
    monkeypatch.setattr(workitem_store, 'repo',
                        workitem_store.WorkitemRepository(
                            str(tmp_path / 'state' / 'workitems.json')))
    monkeypatch.setattr(workitem_projects, 'repo',
                        workitem_projects.ProjectRepository(
                            str(tmp_path / 'state' / 'projects.json')))
    monkeypatch.setattr(agent_nodes, 'shutdownNodeSession',
                        lambda node, sid: True)
    monkeypatch.setattr(agent_nodes, 'nodeModelDecl',
                        lambda node='': {'name': node or 'local',
                                         'models': ['m1', 'm2'], 'default': 'm1'})
    monkeypatch.setattr(model_availability, 'nodeModelStatus', lambda node: {
        'modelStatus': {m: {'usable': True, 'checkedAt': 1, 'error': ''}
                        for m in ('m1', 'm2')},
        'usableModels': ['m1', 'm2']})
    monkeypatch.setattr(model_availability, 'probeNodeModels',
                        lambda node, models=None: pytest.fail('缓存可用时不应发起探测'))
    repo.load()
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    stub = Stub(SimpleNamespace(tmp=tmp_path, repo=repo))
    origCreate = tasks_api.createTaskResponse
    monkeypatch.setattr(tasks_api, 'createTaskResponse', stub.create)
    monkeypatch.setattr(tasks_api, 'deliverMessage', stub.deliver)
    return SimpleNamespace(client=app.test_client(), fresh=app.test_client(),
                           repo=repo, tmp=tmp_path, app=app, stub=stub,
                           origCreate=origCreate, monkeypatch=monkeypatch)


def login(client):
    assert client.post('/login', data={'password': PASSWORD}).status_code == 302


def call(env, method, path, body=None, token=None):
    client = env.fresh if token else env.client
    kw = {'headers': {'X-Agent-Token': token}} if token else {}
    if body is not None:
        kw['data'] = json.dumps(body)
        kw['content_type'] = 'application/json'
    return getattr(client, method)(path, **kw)


def newLeadToken(env, name='甲'):
    resp = call(env, 'post', '/api/settings/agent-tokens', {'name': name})
    assert resp.status_code == 200, resp.get_json()
    token = resp.get_json().get('token') or ''
    lead, _err = leads_store.create(name)
    # 令牌绑定主管（leads_api 的绑定入口）
    bound = call(env, 'post', '/api/settings/leads/%s/tokens' % lead['id'],
                 {'tokenId': resp.get_json().get('id')})
    assert bound.status_code == 200, bound.get_json()
    return token, lead['id']


def newWorkitem(env, lead=''):
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    body = {'projectId': 'p1', 'title': 'API', 'specText': 'x',
            'implModel': 'm1', 'verifyModel': 'm2', 'footprint': ['*.py']}
    if lead:
        body['lead'] = lead
    resp = call(env, 'post', '/api/workitems', body)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()['workItem']['id']


def assertNoWorktreeOrCard(env):
    assert not (env.tmp / 'wt').exists()
    assert workitem_store.repo.list() == []
    assert env.stub.created == []


# ---------------------------------------------------------------- 创建与鉴权

def test_create_list_detail_web_session(env):
    login(env.client)
    wid = newWorkitem(env)
    listed = call(env, 'get', '/api/workitems').get_json()['workItems']
    assert [w['id'] for w in listed] == [wid]
    detail = call(env, 'get', '/api/workitems/%s' % wid).get_json()['workItem']
    assert detail['state'] == workitem_state.IMPLEMENTING
    assert detail['stage'] == 'impl'
    assert detail['implTask'] and detail['tasks']
    # 未登录 401
    assert env.fresh.get('/api/workitems').status_code == 401


def test_workitem_effort_fields_and_task_summary(env):
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    resp = call(env, 'post', '/api/workitems', {
        'projectId': 'p1', 'title': 'effort', 'specText': 'x',
        'implModel': 'm1', 'verifyModel': 'm2',
        'implEffort': 'high', 'verifyEffort': 'max', 'footprint': ['*.py']})
    assert resp.status_code == 201, resp.get_json()
    wi = resp.get_json()['workItem']
    assert wi['implEffort'] == 'high' and wi['verifyEffort'] == 'max'
    assert env.stub.created[0]['effort'] == 'high'
    detail = call(env, 'get', '/api/workitems/%s' % wi['id']).get_json()['workItem']
    assert detail['tasks'][0]['effort'] == 'high'


@pytest.mark.parametrize('field', ['implModel', 'verifyModel'])
def test_create_rejects_cached_unavailable_model_before_worktree(env, monkeypatch, field):
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    unavailable = 'm1' if field == 'implModel' else 'm2'
    status = {m: {'usable': m != unavailable, 'checkedAt': 1,
                  'error': '' if m != unavailable else 'API Key 已过期'}
              for m in ('m1', 'm2')}
    monkeypatch.setattr(model_availability, 'nodeModelStatus', lambda node: {
        'modelStatus': status,
        'usableModels': [m for m in ('m1', 'm2') if m != unavailable]})
    resp = call(env, 'post', '/api/workitems', {
        'projectId': 'p1', 'title': '模型预检', 'specText': 'x',
        'implModel': 'm1', 'verifyModel': 'm2', 'footprint': ['*.py']})
    assert resp.status_code == 400, resp.get_json()
    body = resp.get_json()
    assert body['model'] == unavailable
    assert body['usableModels'] == [m for m in ('m1', 'm2') if m != unavailable]
    assert body['probedModelStatus']['usable'] is False
    assert '不可用' in body['error']
    assertNoWorktreeOrCard(env)


def test_create_rejects_undeclared_model_before_worktree(env, monkeypatch):
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    monkeypatch.setattr(agent_nodes, 'nodeModelDecl',
                        lambda node='': {'name': node or 'local',
                                         'models': ['m1'], 'default': 'm1'})
    monkeypatch.setattr(model_availability, 'nodeModelStatus', lambda node: {
        'modelStatus': {'m1': {'usable': True, 'checkedAt': 1, 'error': ''}},
        'usableModels': ['m1']})
    resp = call(env, 'post', '/api/workitems', {
        'projectId': 'p1', 'title': '白名单', 'specText': 'x',
        'implModel': 'm1', 'verifyModel': 'm2', 'footprint': ['*.py']})
    assert resp.status_code == 400, resp.get_json()
    body = resp.get_json()
    assert body['model'] == 'm2'
    assert body['usableModels'] == ['m1']
    assert body['probedModelStatus'] is None
    assert '不支持模型' in body['error']
    assertNoWorktreeOrCard(env)


@pytest.mark.parametrize('usable', [False, True])
def test_create_workitem_probes_unknown_verify_model(env, monkeypatch, usable):
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    status = {'m1': {'usable': True, 'checkedAt': 1, 'error': ''},
              'm2': {'usable': None, 'checkedAt': 0, 'error': ''}}
    calls = []

    def nodeStatus(node):
        return {'modelStatus': {m: dict(v) for m, v in status.items()
                                if v.get('usable') is not None},
                'usableModels': sorted(m for m, v in status.items()
                                       if v.get('usable') is True)}

    def probe(node, models=None):
        calls.append((node, models))
        status['m2'] = {'usable': usable, 'checkedAt': 2,
                        'error': '' if usable else 'API Key 已过期'}
        return 200, {}

    monkeypatch.setattr(model_availability, 'nodeModelStatus', nodeStatus)
    monkeypatch.setattr(model_availability, 'probeNodeModels', probe)
    resp = call(env, 'post', '/api/workitems', {
        'projectId': 'p1', 'title': '未知模型', 'specText': 'x',
        'implModel': 'm1', 'verifyModel': 'm2', 'footprint': ['*.py']})
    assert calls == [('local', ['m2'])]
    if usable:
        assert resp.status_code == 201, resp.get_json()
        assert len(workitem_store.repo.list()) == 1
        assert (env.tmp / 'wt').is_dir()
    else:
        assert resp.status_code == 400, resp.get_json()
        body = resp.get_json()
        assert body['model'] == 'm2'
        assert body['probedModelStatus']['usable'] is False
        assert '不可用' in body['error']
        assertNoWorktreeOrCard(env)


def test_create_workitem_probe_timeout_returns_400(env, monkeypatch):
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    clock = {'now': 0.0}

    def sleep(sec):
        clock['now'] += sec

    monkeypatch.setattr(model_availability, 'time',
                        SimpleNamespace(monotonic=lambda: clock['now'], sleep=sleep))
    status = {'m1': {'usable': True, 'checkedAt': 1, 'error': ''},
              'm2': {'usable': None, 'checkedAt': 0, 'error': ''}}
    monkeypatch.setattr(model_availability, 'nodeModelStatus', lambda node: {
        'modelStatus': {'m1': dict(status['m1'])}, 'usableModels': ['m1']})
    calls = []
    monkeypatch.setattr(model_availability, 'probeNodeModels',
                        lambda node, models=None: calls.append((node, models)) or (200, {}))
    resp = call(env, 'post', '/api/workitems', {
        'projectId': 'p1', 'title': '探测超时', 'specText': 'x',
        'implModel': 'm1', 'verifyModel': 'm2', 'footprint': ['*.py']})
    assert resp.status_code == 400, resp.get_json()
    body = resp.get_json()
    assert '探测超时' in body['error']
    assert body['model'] == 'm2'
    assert body['usableModels'] == ['m1']
    assert body['probedModelStatus'] is None
    assert calls == [('local', ['m2'])]
    assertNoWorktreeOrCard(env)


def test_create_workitem_legacy_probe_404_still_creates(env, monkeypatch):
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    monkeypatch.setattr(model_availability, 'nodeModelStatus', lambda node: {
        'modelStatus': {'m1': {'usable': True, 'checkedAt': 1, 'error': ''}},
        'usableModels': ['m1']})
    calls = []
    monkeypatch.setattr(model_availability, 'probeNodeModels',
                        lambda node, models=None: calls.append((node, models)) or (404, {}))
    resp = call(env, 'post', '/api/workitems', {
        'projectId': 'p1', 'title': '旧节点', 'specText': 'x',
        'implModel': 'm1', 'verifyModel': 'm2', 'footprint': ['*.py']})
    assert resp.status_code == 201, resp.get_json()
    assert calls == [('local', ['m2'])]
    assert len(workitem_store.repo.list()) == 1


def test_lead_token_sees_only_own(env):
    login(env.client)
    token, leadId = newLeadToken(env)
    mine = newWorkitem(env, lead=leadId)
    otherLead, _err = leads_store.create('乙')
    theirs = newWorkitem(env, lead=otherLead['id'])
    listed = call(env, 'get', '/api/workitems', token=token).get_json()
    assert [w['id'] for w in listed['workItems']] == [mine]
    assert call(env, 'get', '/api/workitems/%s' % theirs,
                token=token).status_code == 403
    assert call(env, 'get', '/api/workitems/%s' % mine,
                token=token).status_code == 200
    # 网页会话全看
    assert len(call(env, 'get', '/api/workitems').get_json()['workItems']) == 2


def test_decision_requires_judgment_and_ownership(env):
    login(env.client)
    wid = newWorkitem(env)
    # 非 needs_judgment 状态决策 → 409
    resp = call(env, 'post', '/api/workitems/%s/decision' % wid,
                {'action': 'cancel'})
    assert resp.status_code == 409
    # 造一个 needs_judgment：实施结果带 questions
    wi = workitem_store.repo.get(wid)
    task = env.repo.get(wi['implTask'])
    worktree = wi['worktree']
    with open(os.path.join(worktree, 'a.py'), 'w', encoding='utf-8') as f:
        f.write('a = 1\n')
    from modules import workitem_git, workitem_pipeline
    workitem_git.run(worktree, ['add', '-A'])
    workitem_git.run(worktree, ['commit', '-m', 'a'])
    task_result.submit(task, {
        'summary': 's', 'commit': workitem_git.head(worktree),
        'tests': {'passed': 1, 'failed': 0, 'skipped': 0},
        'questions': ['用哪个库？']}, via='test')
    workitem_pipeline.tick()
    assert workitem_store.repo.get(wid)['state'] == workitem_state.NEEDS_JUDGMENT
    # 越权决策：别的主管令牌 403
    otherToken, _otherId = newLeadToken(env, '丙')
    resp = call(env, 'post', '/api/workitems/%s/decision' % wid,
                {'action': 'cancel'}, token=otherToken)
    assert resp.status_code == 403, resp.get_json()
    # 网页会话决策：cancel → 终态
    resp = call(env, 'post', '/api/workitems/%s/decision' % wid,
                {'action': 'cancel'})
    assert resp.status_code == 200, resp.get_json()
    assert workitem_store.repo.get(wid)['state'] == workitem_state.CANCELLED


def test_cancel_endpoint(env):
    login(env.client)
    wid = newWorkitem(env)
    resp = call(env, 'post', '/api/workitems/%s/cancel' % wid)
    assert resp.status_code == 200
    assert workitem_store.repo.get(wid)['state'] == workitem_state.CANCELLED
    # 重复取消幂等
    assert call(env, 'post', '/api/workitems/%s/cancel' % wid).status_code == 200
    assert call(env, 'get', '/api/workitems/nope').status_code == 404


# ---------------------------------------------------------------- 项目配置

def test_projects_crud_web_only(env):
    login(env.client)
    projects = call(env, 'get', '/api/settings/projects').get_json()['projects']
    assert [p['id'] for p in projects] == ['deskport']
    # 令牌不能碰项目配置（/api/settings 不走令牌通道）
    assert env.fresh.get('/api/settings/projects').status_code == 401
    # 新增
    repo = env.tmp / 'repo2'
    (repo / '.git').mkdir(parents=True)
    resp = call(env, 'post', '/api/settings/projects', {
        'id': 'other', 'name': '别的仓库', 'repoPath': str(repo),
        'worktreeRoot': str(env.tmp / 'wt2')})
    assert resp.status_code == 200, resp.get_json()
    assert len(call(env, 'get', '/api/settings/projects').get_json()
               ['projects']) == 2
    # 改
    resp = call(env, 'post', '/api/settings/projects', {
        'id': 'other', 'name': '改名了', 'repoPath': str(repo),
        'worktreeRoot': str(env.tmp / 'wt2')})
    assert resp.status_code == 200
    assert workitem_projects.repo.get('other')['name'] == '改名了'
    # 非法：node 非 local / repoPath 不存在
    resp = call(env, 'post', '/api/settings/projects', {
        'id': 'bad', 'name': 'x', 'repoPath': str(repo),
        'worktreeRoot': str(env.tmp / 'wt3'), 'node': 'node-1'})
    assert resp.status_code == 400 and 'node' in resp.get_json()['fields']
    # 删（内置不可删）
    resp = call(env, 'delete', '/api/settings/projects/deskport')
    assert resp.status_code == 400
    resp = call(env, 'delete', '/api/settings/projects/other')
    assert resp.status_code == 200
    assert workitem_projects.repo.get('other') is None
    assert call(env, 'delete', '/api/settings/projects/other').status_code == 404


def test_engine_creates_task_without_request_context(env):
    """批次 G2 回归：流水线在后台线程建任务只有 app 上下文（没有请求）——
    createTaskResponse 里的审计调用不能读 request.remote_addr 炸掉。"""
    from flask import g
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    workitem_projects.repo.load()
    env.monkeypatch.setattr(tasks_api, 'createTaskResponse', env.origCreate)
    env.monkeypatch.setattr(configMod, 'getWorkDirs', lambda: [str(env.tmp)])
    with env.app.app_context():
        g.agentTokenName = '流水线'      # 流水线建卡的署名（触发审计分支）
        g.agentLead = ''
        payload, code = tasks_api.createTaskResponse({
            'prompt': '流水线建卡回归', 'cwd': str(env.tmp),
            'expects': '', 'workItemId': 'wi-regres'}, start=False)
    assert code == 202, (code, payload)
    task = (payload.get('task') or {})
    assert task.get('owner') == '流水线'
    stored = env.repo.get(task['id'])
    assert stored.get('workItemId') == 'wi-regres'
    assert stored.get('expects') == ''


# ---------------------------------------------------------------- 规格归属（批次 G3）

def test_create_rejects_spec_outside_project(env):
    """11-17 拔尖人才反馈：相对 specPath + 缺省项目 → talent 规格被派进
    deskport 仓库开工且无警告。现在：相对路径拒、仓库外绝对路径拒。"""
    login(env.client)
    repo = makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    (env.tmp / 'repo' / 'spec.md').write_text('仓库内规格\n', encoding='utf-8')
    outside = env.tmp / 'elsewhere.md'
    outside.write_text('仓库外规格\n', encoding='utf-8')
    base = {'projectId': 'p1', 'implModel': 'm1', 'verifyModel': 'm2',
            'footprint': ['*.py']}
    # 仓库内绝对路径：放行（201 由桩接管，不断言任务细节）
    ok = call(env, 'post', '/api/workitems',
              dict(base, title='ok', specPath=str(env.tmp / 'repo' / 'spec.md')))
    assert ok.status_code == 201, ok.get_json()
    # 仓库外绝对路径：400，报错点名项目与仓库
    bad = call(env, 'post', '/api/workitems',
               dict(base, title='bad', specPath=str(outside)))
    assert bad.status_code == 400, bad.get_json()
    assert 'specPath' in bad.get_json()['error']
    assert str(repo) in bad.get_json()['error']
    # 相对路径：400（服务端 CWD 不可预期，正是误派的形态）
    rel = call(env, 'post', '/api/workitems',
               dict(base, title='rel', specPath='spec.md'))
    assert rel.status_code == 400, rel.get_json()
    assert 'specPath' in rel.get_json()['error']
    # specText 不受影响（全文内联，无归属问题）
    text = call(env, 'post', '/api/workitems',
                dict(base, title='text', specText='全文规格'))
    assert text.status_code == 201, text.get_json()


def test_create_unknown_project_lists_available(env):
    """项目 404 带回可用清单：主管不再盲猜 id（G3 发现通道）。"""
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    resp = call(env, 'post', '/api/workitems', {
        'projectId': 'nope', 'specText': 'x', 'implModel': 'm1',
        'verifyModel': 'm2', 'footprint': ['*.py']})
    assert resp.status_code == 404, resp.get_json()
    body = resp.get_json()
    assert 'nope' in body['error']
    avail = {p['id']: p for p in body['availableProjects']}
    assert 'p1' in avail
    assert all(p['name'] and p['repoPath'] for p in avail.values())


def test_projects_readable_by_agent_token(env):
    """G3：GET /api/settings/projects 对持全权令牌的智能体只读开放
    （wi new --project 的发现通道）；写操作仍归网页会话。"""
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    token, _lead = newLeadToken(env)
    got = call(env, 'get', '/api/settings/projects', token=token)
    assert got.status_code == 200, got.get_json()
    assert 'p1' in [p['id'] for p in got.get_json()['projects']]
    # 无令牌仍 401；全权令牌可建/删（批次 REMOTE+，2026-11-18 主人拍板）
    assert env.fresh.get('/api/settings/projects').status_code == 401
    posted = call(env, 'post', '/api/settings/projects',
                  {'id': 'x', 'name': 'x', 'repoPath': str(env.tmp / 'repo'),
                   'worktreeRoot': str(env.tmp / 'wtx')}, token=token)
    assert posted.status_code == 200, posted.get_json()
    removed = call(env, 'delete', '/api/settings/projects/x', token=token)
    assert removed.status_code == 200, removed.get_json()


def test_decision_continue_target_routes_note(env, monkeypatch):
    """反馈 e1d5eae0：continue 的说明按 target 显式投递，不靠 judgmentFrom。

    返工满上限、judgmentFrom=verifying 时，主管写给实施方的话旧行为会投进
    验收会话、验收方当即开始动手改——现在 target=impl 指名给实施会话。
    """
    login(env.client)
    wid = newWorkitem(env)
    wi = workitem_store.repo.get(wid)
    task = env.repo.get(wi['implTask'])
    worktree = wi['worktree']
    with open(os.path.join(worktree, 'a.py'), 'w', encoding='utf-8') as f:
        f.write('a = 1\n')
    from modules import workitem_git, workitem_pipeline
    workitem_git.run(worktree, ['add', '-A'])
    workitem_git.run(worktree, ['commit', '-m', 'a'])
    task_result.submit(task, {
        'summary': 's', 'commit': workitem_git.head(worktree),
        'tests': {'passed': 1, 'failed': 0, 'skipped': 0},
        'questions': ['用哪个库？']}, via='test')
    workitem_pipeline.tick()
    assert workitem_store.repo.get(wid)['state'] == workitem_state.NEEDS_JUDGMENT
    # 非法 target → 400
    resp = call(env, 'post', '/api/workitems/%s/decision' % wid,
                {'action': 'continue', 'target': 'nope'})
    assert resp.status_code == 400
    # 合法：状态回 implementing（judgmentFrom 缺省 implementing）
    resp = call(env, 'post', '/api/workitems/%s/decision' % wid,
                {'action': 'continue', 'target': 'impl', 'text': '按 A 方案'})
    assert resp.status_code == 200, resp.get_json()
    assert workitem_store.repo.get(wid)['state'] == workitem_state.IMPLEMENTING


def test_decision_continue_target_impl_from_integrating(env, monkeypatch):
    """集成失败后 target=impl 必须回实施流，不能重跑同一失败集成。"""
    login(env.client)
    wid = newWorkitem(env)
    wi = workitem_store.repo.get(wid)
    wi['state'] = workitem_state.NEEDS_JUDGMENT
    wi['judgmentFrom'] = workitem_state.INTEGRATING
    workitem_store.repo.save()
    from modules import workitem_integrate
    monkeypatch.setattr(workitem_integrate, 'start',
                        lambda *a, **k: pytest.fail('target=impl 不该重跑集成'))
    resp = call(env, 'post', '/api/workitems/%s/decision' % wid,
                {'action': 'continue', 'target': 'impl', 'text': '回实施修门禁'})
    assert resp.status_code == 200, resp.get_json()
    assert workitem_store.repo.get(wid)['state'] == workitem_state.IMPLEMENTING
    assert any('回实施修门禁' in m[1] for m in env.stub.messages)


def test_shared_files_do_not_serialize_workitems(env):
    """项目共享登记文件不参与足迹互斥，避免 registry.json 串行所有工作项。"""
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    project = workitem_projects.repo.get('p1')
    project['sharedFiles'] = ['homework/tests/registry.json']
    workitem_projects.repo.put(project)
    body = {'projectId': 'p1', 'specText': 'x', 'implModel': 'm1',
            'verifyModel': 'm2', 'footprint': ['homework/tests/registry.json']}
    first = call(env, 'post', '/api/workitems', dict(body, title='甲'))
    second = call(env, 'post', '/api/workitems', dict(body, title='乙'))
    assert first.status_code == 201, first.get_json()
    assert second.status_code == 201, second.get_json()
    assert workitem_store.repo.get(first.get_json()['workItem']['id'])['state'] \
        == workitem_state.IMPLEMENTING
    assert workitem_store.repo.get(second.get_json()['workItem']['id'])['state'] \
        == workitem_state.IMPLEMENTING


def test_project_shared_files_roundtrip(env):
    login(env.client)
    makeRepo(env.tmp, 'echo ok', 'echo ok', env.monkeypatch)
    project = workitem_projects.repo.get('p1')
    project['sharedFiles'] = ['homework/tests/registry.json']
    project['gateTimeoutSec'] = 1500
    resp = call(env, 'post', '/api/settings/projects', project)
    assert resp.status_code == 200, resp.get_json()
    listed = call(env, 'get', '/api/settings/projects').get_json()['projects']
    assert next(p for p in listed if p['id'] == 'p1')['sharedFiles'] \
        == ['homework/tests/registry.json']
    assert next(p for p in listed if p['id'] == 'p1')['gateTimeoutSec'] == 1500
