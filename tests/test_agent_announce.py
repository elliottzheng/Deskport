# -*- coding: utf-8 -*-
"""批次 BD 系统公告：广播范围 / 唤醒旁路 / 频控 / 权限 / 审计 + 设置页读端点。

规格 .drive/批次BD-系统公告.md §4：只 active 收到（retired/paused 零条目）；
announce 在 URGENT_KINDS → hosted 收方立即唤醒旁路生效（桩 deliverMessage 实证）；
command_view pending 不含 announce（加例在 test_command_view.py）；频控 429、
权限（非全权令牌 403、未认证 401）。全部桩化：config.statePath 指到 tmp，
唤醒不起真 kimi——托管任务白盒造成、deliverMessage 打桩；后台扫掠线程在夹具里
换成空操作（照 test_leads_inbox_api.py）。
"""
import json
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import events as eventsMod
from modules import leads_announce, leads_inbox, leads_store
from modules import tasks_api
from modules import tasks_store as store
from modules.tasks_store import TaskRepository

PASSWORD = 'bd-test-pw'


@pytest.fixture
def env(tmp_path, monkeypatch):
    audit = []
    cfgfile = tmp_path / 'config.json'
    cfgfile.write_text(json.dumps({'password': PASSWORD}), encoding='utf-8')

    def statePathInTmp(filename):
        target = tmp_path / 'state' / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        return str(target)

    def fakeLog(action, target='', result='ok', detail='', ip=''):
        audit.append({'action': action, 'target': target, 'detail': detail})

    monkeypatch.setattr(configMod, 'CONFIG_PATH', str(cfgfile))
    monkeypatch.setattr(configMod, 'statePath', statePathInTmp)
    monkeypatch.setattr(eventsMod, 'log', fakeLog)
    configMod._cache.update(mtime=None, data=None)
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    monkeypatch.setattr(store, 'repo', repo)
    monkeypatch.setattr(leads_inbox, 'sweepOnce', lambda: None)
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(app=app, client=app.test_client(),
                           fresh=app.test_client(), audit=audit, repo=repo,
                           tmp=tmp_path, monkeypatch=monkeypatch)


def login(env):
    assert env.client.post('/login',
                           data={'password': PASSWORD}).status_code == 302


def announce(env, body, token=None):
    """令牌通道走 fresh（无 Cookie）；不给 token 走会话态 client（网页会话）。"""
    if token:
        return env.fresh.post('/api/agent/announce', data=json.dumps(body),
                              content_type='application/json',
                              headers={'X-Agent-Token': token})
    return env.client.post('/api/agent/announce', data=json.dumps(body),
                           content_type='application/json')


def newToken(env, name='T1', scopes=None):
    body = {'name': name}
    if scopes:
        body['scopes'] = scopes
    resp = env.client.post('/api/settings/agent-tokens',
                           data=json.dumps(body),
                           content_type='application/json')
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()['token']


def newLead(env, name, status=None):
    resp = env.client.post('/api/settings/leads',
                           data=json.dumps({'name': name}),
                           content_type='application/json')
    assert resp.status_code == 201, resp.get_json()
    lid = resp.get_json()['lead']['id']
    if status:
        resp = env.client.patch('/api/settings/leads/%s' % lid,
                                data=json.dumps({'status': status}),
                                content_type='application/json')
        assert resp.status_code == 200, resp.get_json()
    return lid


def auditOf(env, action):
    return [a for a in env.audit if a['action'] == action]


def _hostedShape(env, leadId, taskId='tk-wake'):
    """白盒把主管造成托管形状（kind=hosted + taskId，照 test_agent_peer）。"""
    lead = leads_store.get(leadId)
    lead['kind'] = 'hosted'
    lead['taskId'] = taskId
    table = leads_store._load()
    table[leadId] = lead
    leads_store._save(table)


def _stubDelivery(env):
    """桩 deliverMessage：返回投递文本列表（不起真 kimi）。"""

    class Repo:
        def load(self):
            pass

        def get(self, taskId):
            return {'id': taskId, 'status': 'running'}
    env.monkeypatch.setattr(leads_inbox.store, 'repo', Repo())
    delivered = []
    env.monkeypatch.setattr(tasks_api, 'deliverMessage',
                            lambda task, text, mode, by='': (
                                delivered.append(text) or ({'ok': True}, 200)))
    return delivered


# ---------------------------------------------------------------- 广播范围

def test_broadcast_only_active_leads(env):
    """规格 §4：只 active 收到；retired/paused 零条目（排空对她们无影响）。"""
    login(env)
    tok = newToken(env, 'T1')
    active = newLead(env, '甲')
    paused = newLead(env, '乙', status='paused')
    retired = newLead(env, '丙', status='retired')

    resp = announce(env, {'text': '系统更新预告：约 5 分钟后开始',
                          'level': 'warn'}, token=tok)
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body['ok'] is True and body['count'] == 1
    assert body['level'] == 'warn'
    assert [s['leadId'] for s in body['sent']] == [active]

    entries = leads_inbox.readAll(active)
    assert len(entries) == 1
    e = entries[0]
    assert e['dir'] == 'up' and e['kind'] == 'announce'
    assert e['text'] == '系统更新预告：约 5 分钟后开始'
    assert e['ref']['level'] == 'warn'
    assert leads_inbox.readAll(paused) == []
    assert leads_inbox.readAll(retired) == []


def test_announce_in_urgent_kinds():
    """announce 必须留在 URGENT_KINDS（重启预告及时到；改坏即红）。"""
    assert 'announce' in leads_inbox.URGENT_KINDS


# ---------------------------------------------------------------- 唤醒旁路

def test_announce_wakes_hosted_recipient(env):
    """规格 §4：hosted 收方立即唤醒旁路生效（桩 deliverMessage 实证）。"""
    login(env)
    tok = newToken(env, 'T1')
    L = newLead(env, '甲')
    _hostedShape(env, L)
    delivered = _stubDelivery(env)

    resp = announce(env, {'text': '系统更新预告：约 5 分钟后开始',
                          'level': 'warn'}, token=tok)
    assert resp.status_code == 200
    # 没调 sweep：announce 走立即旁路（URGENT_KINDS），不等合并窗口
    assert len(delivered) == 1 and '系统更新预告' in delivered[0]


def test_announce_removed_from_urgent_breaks_wake(env):
    """改坏即红自证：announce 不在 URGENT_KINDS → 窗口内不投递。"""
    login(env)
    tok = newToken(env, 'T1')
    L = newLead(env, '甲')
    _hostedShape(env, L)
    delivered = _stubDelivery(env)
    env.monkeypatch.setattr(configMod, 'getLeadWakeMergeSec', lambda: 600)
    env.monkeypatch.setattr(leads_inbox, 'URGENT_KINDS',
                            tuple(k for k in leads_inbox.URGENT_KINDS
                                  if k != 'announce'))

    assert announce(env, {'text': '预告'}, token=tok).status_code == 200
    leads_inbox._wakeHosted(leads_store.get(L), time.time() + 1)
    assert delivered == []


# ---------------------------------------------------------------- 权限与频控

def test_announce_requires_full_scope(env):
    """规格 §4：非全权令牌 403（need=full）；未认证 401。"""
    login(env)
    limited = newToken(env, '仅派活', scopes=['share'])
    resp = announce(env, {'text': 'x'}, token=limited)
    assert resp.status_code == 403
    assert resp.get_json()['need'] == 'announce'  # 全权或公告专用 scope
    assert env.fresh.post('/api/agent/announce',
                          data=json.dumps({'text': 'x'}),
                          content_type='application/json').status_code == 401


def test_announce_rate_limit(env):
    """规格 §4：每令牌每分钟 5 条，第 6 条 429 带 retryAfter。"""
    login(env)
    tok = newToken(env, 'T1')
    newLead(env, '甲')
    for i in range(leads_announce.RATE_PER_MIN):
        resp = announce(env, {'text': '第 %d 条' % i}, token=tok)
        assert resp.status_code == 200, resp.get_json()
    resp = announce(env, {'text': '超额'}, token=tok)
    assert resp.status_code == 429
    assert resp.get_json()['retryAfter'] >= 1


# ---------------------------------------------------------------- 网页会话通道

def test_announce_web_session_channel(env):
    """规格 §2：网页会话（用户用）与令牌通道同权；审计发送方=网页会话。"""
    login(env)
    L = newLead(env, '甲')
    resp = announce(env, {'text': '用户发的通告', 'level': 'info'})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['count'] == 1
    entries = leads_inbox.readAll(L)
    assert entries[0]['kind'] == 'announce' and entries[0]['ref']['level'] == 'info'
    rows = auditOf(env, 'lead.announce')
    assert len(rows) == 1 and rows[0]['target'] == '网页会话'
    assert 'count=1' in rows[0]['detail'] and 'info' in rows[0]['detail']


def test_announce_audit_token_sender(env):
    """规格 §2：审计 lead.announce 记发送方（令牌名）、条数、level。"""
    login(env)
    tok = newToken(env, '部署脚本')
    newLead(env, '甲')
    assert announce(env, {'text': '预告', 'level': 'warn'},
                    token=tok).status_code == 200
    rows = auditOf(env, 'lead.announce')
    assert len(rows) == 1
    assert rows[0]['target'] == '部署脚本'
    assert 'count=1' in rows[0]['detail'] and 'warn' in rows[0]['detail']


# ---------------------------------------------------------------- 请求体校验

def test_announce_body_validation(env):
    """text 必填、level 白名单、ttlSec 非负整数；超长 text 服务端裁剪。"""
    login(env)
    tok = newToken(env, 'T1')
    L = newLead(env, '甲')
    assert announce(env, {'text': '  '}, token=tok).status_code == 400
    assert announce(env, {}, token=tok).status_code == 400
    assert announce(env, {'text': 'x', 'level': 'debug'},
                    token=tok).status_code == 400
    assert announce(env, {'text': 'x', 'ttlSec': -1}, token=tok).status_code == 400
    assert announce(env, {'text': 'x', 'ttlSec': 'soon'},
                    token=tok).status_code == 400
    assert announce(env, {'text': 'x', 'ttlSec': 3600},
                    token=tok).status_code == 200
    entries = leads_inbox.readAll(L)
    assert entries[-1]['ref']['ttlSec'] == 3600
    # level 缺省 info；text 超 MAX_TEXT 裁剪（不 400、不撑爆存储）
    assert announce(env, {'text': '长' * 500}, token=tok).status_code == 200
    assert len(leads_inbox.readAll(L)[-1]['text']) == leads_announce.MAX_TEXT
    assert leads_inbox.readAll(L)[0]['ref']['level'] == 'info'


# ---------------------------------------------------------------- 设置页读端点

def test_settings_inbox_read_endpoint(env):
    """设置页主管收件箱：网页会话只读 up 条目；after 增量；note 引用红线。"""
    login(env)
    L = newLead(env, '甲')
    assert leads_inbox.append(L, 'up', 'announce', '预告一条') == 1
    assert leads_inbox.append(L, 'up', 'report', '汇报一条') == 2
    resp = env.client.get('/api/settings/leads/%s/inbox' % L)
    assert resp.status_code == 200
    body = resp.get_json()
    assert [e['kind'] for e in body['entries']] == ['announce', 'report']
    assert body['lastSeq'] == 2
    assert body['lead'] == {'id': L, 'name': '甲'}
    assert body['note'] == leads_inbox.QUOTE_NOTE
    resp = env.client.get('/api/settings/leads/%s/inbox?after=1' % L)
    assert [e['seq'] for e in resp.get_json()['entries']] == [2]
    # 坏 after 不当 500（按 0 处理）
    assert env.client.get('/api/settings/leads/%s/inbox?after=abc' % L
                          ).status_code == 200
    # 不存在 404；管理面同鉴权档：令牌打来一律 401
    assert env.client.get('/api/settings/leads/ld_nope/inbox'
                          ).status_code == 404
    tok = newToken(env, 'T1')
    assert env.fresh.get('/api/settings/leads/%s/inbox' % L,
                         headers={'X-Agent-Token': tok}).status_code == 401


def test_announce_dedicated_token_only_announce(env):
    """公告专用令牌（config announceToken）：只放行 announce，其余面 403。

    实测教训：prod federationToken 为空，deploy 预告一直被跳过——专用令牌
    不依赖联邦令牌、也不是全权，泄漏影响面只有发公告（频控仍在）。
    """
    login(env)
    newLead(env, '甲')
    cfg = json.loads((env.tmp / 'config.json').read_text(encoding='utf-8'))
    cfg['announceToken'] = 'ann-test'
    (env.tmp / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
    configMod._cache.update(mtime=None, data=None)
    resp = announce(env, {'text': '预告', 'level': 'warn'},
                    token='ann-test')
    assert resp.status_code == 200 and resp.get_json()['count'] == 1
    # 三种带令牌的头都要拦（Neon P0: X-Deskport-Token 曾绕过守卫清单）
    for hdr in [{'X-Agent-Token': 'ann-test'},
                {'Authorization': 'Bearer ann-test'},
                {'X-Deskport-Token': 'ann-test'}]:
        for method, path in [('GET', '/api/agent/hosts'),
                             ('GET', '/api/settings/projects'),
                             ('GET', '/api/capability/me'),
                             ('POST', '/api/feedback'),
                             ('GET', '/api/agent/announce')]:
            r = env.fresh.open(path, method=method, headers=hdr)
            assert r.status_code == 403, (hdr, method, path, r.status_code)
