# -*- coding: utf-8 -*-
"""批次 U 指挥台：pending 三类（审批 / 汇报 / 出问题）+ 批次 BD 加例。

从 test_command_view.py 按主题拆出（批次 BD 拆预算：原文件已贴 400 行上限，
pending 测试迁到本文件，断言逐字未改；分组/裁剪/状态/体积回归留在原文件）。
BD 加例：announce（系统公告）永远不进「等你处理」——公告不是待办。
全部桩化：config.statePath 与任务仓储指到 tmp，后台扫掠线程在夹具里换成
空操作（照 test_command_view.py）。
"""
import json
from types import SimpleNamespace

import pytest

import config as configMod
from modules import command_view, events as eventsMod, leads_inbox, leads_store
from modules import tasks_store as store
from modules.tasks_store import TaskRepository

PASSWORD = 'pw-123456'
NOW = 1_800_000_000.0            # 固定"现在"，24h 窗口断言不看真时钟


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
    monkeypatch.setattr(eventsMod, 'log', lambda *a, **kw: None)
    configMod._cache.update(mtime=None, data=None)
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    # G2：overview 也读工作项存储——别把 lazy 单件绑到本用例的 tmp（否则同进程
    # 后续用例的 overview 会读到本用例留下的工作项）
    from modules import workitem_store
    monkeypatch.setattr(workitem_store, 'repo', workitem_store.WorkitemRepository(
        str(tmp_path / 'workitems.json')))
    monkeypatch.setattr(leads_inbox, 'sweepOnce', lambda: None)
    # 冻结 command_view 的"现在"：24h 窗口与在忙判定不看真时钟
    monkeypatch.setattr(command_view, 'time',
                        SimpleNamespace(time=lambda: NOW))
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), fresh=app.test_client(),
                           repo=repo, tmp=tmp_path, app=app)


def login(client):
    assert client.post('/login', data={'password': PASSWORD}).status_code == 302


def call(env, method, path, body=None, token=None):
    client = env.fresh if token else env.client
    kw = {'headers': {'X-Agent-Token': token}} if token else {}
    if body is not None:
        kw['data'] = json.dumps(body)
        kw['content_type'] = 'application/json'
    return getattr(client, method)(path, **kw)


def newToken(env, name='T1'):
    resp = call(env, 'post', '/api/settings/agent-tokens', {'name': name})
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def newLead(env, name='甲', **kw):
    body = {'name': name}
    body.update(kw)
    resp = call(env, 'post', '/api/settings/leads', body)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()['lead']['id']


def putTask(env, tid, **kw):
    """直接往仓储放一个任务（不跑 runner）；默认 waiting + 无主管。"""
    task = {'id': tid, 'title': tid, 'prompt': 'p', 'status': 'waiting',
            'events': [], 'seq': 1, 'lead': '', 'node': 'local',
            'mode': 'default', 'resultFiles': [], 'workspace': 'ws',
            'createdAt': NOW - 3600, 'lastActiveAt': NOW - 60, 'endedAt': 0}
    task.update(kw)
    env.repo.put(task)
    return task


def permEvent(task, requestId='rq-1', name='Bash', args=None):
    event = {'seq': 9, 'at': NOW - 30, 'type': 'permission_request',
             'requestId': requestId, 'name': name,
             'args': args if args is not None else {'command': 'ls -la /tmp'},
             'options': [{'optionId': 'o1', 'name': '允许', 'kind': 'allow_once'},
                         {'optionId': 'o2', 'name': '总是允许',
                          'kind': 'allow_always'}]}
    task['events'].append(event)
    task['pendingPermission'] = requestId
    return event


def overview(env):
    resp = call(env, 'get', '/api/command/overview')
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


# ---------------------------------------------------------------- pending 审批

def test_pending_permission_row(env):
    """例 2：挂起审批 → 待办一行，含工具名/参数摘要/options/所属主管。"""
    login(env.client)
    lead = newLead(env, '甲')
    task = putTask(env, 't1', lead=lead, status='running', owner='kimi-code')
    permEvent(task, args={'command': 'ls -la', 'description': '看看目录里有什么'})
    data = overview(env)
    rows = [p for p in data['pending'] if p['kind'] == 'permission']
    assert len(rows) == 1
    row = rows[0]
    assert row['taskId'] == 't1' and row['leadId'] == lead
    assert row['requestId'] == 'rq-1' and row['title'] == 'Bash'
    # U3：命令单独一条（不再把 command 和其它值糊成一行），用途/派活令牌也带上
    assert row['detail'] == 'ls -la'
    assert row['purpose'] == '看看目录里有什么'
    assert row['owner'] == 'kimi-code'
    assert [o['optionId'] for o in row['options']] == ['o1', 'o2']
    # 名下有审批 → 主管卡片标「等你」
    assert data['leads'][0]['state'] == 'waiting_you'


def test_pending_permission_detail_truncated(env):
    """参数摘要 ≤80 字：长值截断，不把待办行撑爆。"""
    login(env.client)
    task = putTask(env, 't1', status='running')
    permEvent(task, args={'command': 'y' * 200, 'path': '/tmp/b.txt'})
    row = [p for p in overview(env)['pending']
           if p['kind'] == 'permission'][0]
    assert len(row['detail']) == 80 and set(row['detail']) == {'y'}


def test_pending_permission_without_event(env):
    """审批事件被事件流上限挤掉：行还在（工具名兜底），options 为空。"""
    login(env.client)
    task = putTask(env, 't1', status='running')
    task['pendingPermission'] = 'rq-gone'
    data = overview(env)
    rows = [p for p in data['pending'] if p['kind'] == 'permission']
    assert len(rows) == 1
    assert rows[0]['title'] == '工具调用' and rows[0]['options'] == []


# ---------------------------------------------------------------- pending 汇报

def test_pending_reports_and_read_clears(env):
    """例 3：两条未读汇报 → 两行；已读到较新一条 → 两行都消失。"""
    login(env.client)
    lead = newLead(env, '乙')
    assert leads_inbox.append(lead, 'down', 'report', '第一段：跑完了') == 1
    assert leads_inbox.append(lead, 'down', 'report',
                              '第二段：\n换行只显示首行') == 2
    data = overview(env)
    rows = [p for p in data['pending'] if p['kind'] == 'report']
    bySeq = {r['seq']: r for r in rows}
    assert set(bySeq) == {1, 2}
    assert bySeq[1]['detail'] == '第一段：跑完了'
    assert bySeq[2]['detail'] == '第二段：'
    assert all(r['title'] == '乙' and r['leadId'] == lead for r in rows)
    assert data['leads'][0]['unreadReports'] == 2
    assert data['leads'][0]['state'] == 'waiting_you'

    resp = call(env, 'post', '/api/command/leads/%s/reports/read' % lead,
                {'seq': 2})
    assert resp.status_code == 200
    assert resp.get_json() == {'ok': True, 'reportSeq': 2}
    data = overview(env)
    assert [p for p in data['pending'] if p['kind'] == 'report'] == []
    assert data['leads'][0]['unreadReports'] == 0
    # 已读不删条目：最近一条汇报仍在卡片上
    assert data['leads'][0]['lastReport']['seq'] == 2


def test_down_notice_keeps_its_own_kind(env):
    """L 返工：down 侧的 notice（L1 主管超时提醒 / 批次 A 主管自己待批
    提示）按条目自己的 kind 进指挥台，不能一律显示成「汇报」。"""
    login(env.client)
    lead = newLead(env, '乙')
    assert leads_inbox.append(lead, 'down', 'notice',
                              '主管 乙 有 1 条下属消息超过 10 分钟未处理') == 1
    data = overview(env)
    rows = [p for p in data['pending'] if p['seq'] == 1]
    assert len(rows) == 1 and rows[0]['kind'] == 'notice'
    assert rows[0]['title'] == '乙' and '未处理' in rows[0]['detail']


def test_pending_excludes_announce(env):
    """批次 BD：announce（系统公告，up 侧）永远不进「等你处理」——公告
    不是待办；未读汇报计数也不含它。"""
    login(env.client)
    lead = newLead(env, '甲')
    assert leads_inbox.append(lead, 'up', 'announce',
                              '系统更新预告：约 5 分钟后开始') == 1
    assert leads_inbox.append(lead, 'down', 'report', '跑完了') == 2
    data = overview(env)
    assert all(p['kind'] != 'announce' for p in data['pending'])
    rows = [p for p in data['pending'] if p['kind'] == 'report']
    assert len(rows) == 1 and rows[0]['seq'] == 2
    assert data['leads'][0]['unreadReports'] == 1      # 公告不算未读汇报


def test_report_pending_skips_announce_kind():
    """批次 BD 防御支线：_reportPending 显式排除 announce——防以后聚合面
    扩大到 up 条目时公告混进待办（down 侧 append 会归一 kind，合成条目直测）。
    """
    rows = command_view._reportPending({'id': 'ld_1', 'name': '甲'}, [
        {'seq': 1, 'kind': 'announce', 'at': 1, 'text': '公告一条'},
        {'seq': 2, 'kind': 'report', 'at': 2, 'text': '汇报一条'},
    ])
    assert [r['kind'] for r in rows] == ['report']


def test_reports_read_only_increases(env):
    """reports-read 只增不减；坏入参与不存在的主管有明确错误。"""
    login(env.client)
    lead = newLead(env, '乙')
    for seq in (3, 1, 2):
        resp = call(env, 'post', '/api/command/leads/%s/reports/read' % lead,
                    {'seq': seq})
        assert resp.get_json()['reportSeq'] == 3
    assert call(env, 'post', '/api/command/leads/ld_nope/reports/read',
                {'seq': 1}).status_code == 404
    assert call(env, 'post', '/api/command/leads/%s/reports/read' % lead,
                {}).status_code == 400
    assert call(env, 'post', '/api/command/leads/%s/reports/read' % lead,
                {'seq': 'abc'}).status_code == 400
    assert call(env, 'post', '/api/command/leads/%s/reports/read' % lead,
                {'seq': 5}).get_json()['reportSeq'] == 5


# ---------------------------------------------------------------- pending 出问题

def test_pending_problems_and_window(env):
    """例 4：failed/interrupted/空转/静默都进待办，超 24h 的不进。"""
    login(env.client)
    lead = newLead(env, '甲')
    putTask(env, 'f1', lead=lead, status='failed',
            error='连接崩了\n第二行不该出现', endedAt=NOW - 3600)
    putTask(env, 'i1', lead=lead, status='interrupted', endedAt=NOW - 7200)
    putTask(env, 'old', lead=lead, status='failed', error='太久了',
            endedAt=NOW - 25 * 3600)
    putTask(env, 'silent', lead=lead, status='done',
            lastTurn={'silent': True}, endedAt=NOW - 7200)
    putTask(env, 'empty-old', lead=lead, status='done',
            lastTurn={'empty': True}, endedAt=NOW - 25 * 3600)
    data = overview(env)
    rows = {p['taskId']: p for p in data['pending'] if p['kind'] == 'problem'}
    assert set(rows) == {'f1', 'i1', 'silent'}
    assert rows['f1']['detail'] == '连接崩了'
    assert rows['i1']['detail'].startswith('任务中断了')
    assert '终稿' in rows['silent']['detail']
    assert all(p['leadId'] == lead for p in rows.values())
