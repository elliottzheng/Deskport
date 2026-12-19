# -*- coding: utf-8 -*-
"""批次 R 问题 1：重启后续接撞 409——先跟完旧回合再投新消息，不判失败。

形态 A（调查 §3，5 例中 4 例）：web 重启时回合正卡在工具调用上，节点侧
kimi 进程继续跑；主控发消息触发续接 → 新会话线程 attach 到节点上仍在
running 的同一会话 → prompt 被节点 409 → 任务直接 failed、新消息丢失，
之后旧回合的 tool/tool_result 还在继续到达。

本文件用假节点（不起真 kimi）：stub nodeRequest/findNode，_streamLoop
置空、事件由测试直喂 _handleEvent（与 test_r45a_replay 同款手法）。
另覆盖问题 2 的产品根因回归：并发 save 互撞丢持久化（store_io）。
"""
import hashlib
import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest

import config as configMod
from modules import agent_busy
from modules import task_wake
from modules import events as eventsMod
from modules import tasks_api
from modules import tasks_store as store
from modules import tasks_runner as runner
from modules import agent_nodes as nodesMod
from modules.tasks_store import TaskRepository

TOKEN = 'tok-' + 'r' * 24
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
H = {'X-Agent-Token': TOKEN}

FOLLOWUP = '重启后续聊'


class FakeNode:
    """假节点：prompt 按计划返回 409/202，会话 running 可切，决策落账。"""

    def __init__(self):
        self.prompts = []        # 按序收到的 prompt 文本
        self.promptPaths = []    # 每次 POST prompt 的路径
        self.promptPlan = []     # 每次 POST prompt 的返回码（空则 202）
        self.running = True
        self.cancels = 0
        self.permissions = []    # (requestId, optionId)
        self.deleted = ''        # clearOrphanTurn 杀掉的 sid/kimiSessionId
        self.createCalls = []    # POST /api/sessions 的 payload
        self.createKid = 'k1'    # create 返回的 kimiSessionId
        self.lock = threading.Lock()

    def request(self, node, method, path, payload=None, timeout=30):
        if method == 'POST' and path == '/api/sessions':
            with self.lock:
                self.createCalls.append(dict(payload or {}))
                sid = 'sn%d' % len(self.createCalls)
            return 200, {'sid': sid, 'kimiSessionId': self.createKid,
                         'attachSeq': 0, 'replayCount': 0}
        if method == 'GET' and path == '/api/sessions':
            # clearOrphanTurn 的孤儿回合探测（反馈 25ce93fe）
            with self.lock:
                running = self.running
            return 200, {'sessions': [
                {'sid': 'sn1', 'kimiSessionId': 'k1', 'running': running,
                 'dead': False}]}
        if method == 'DELETE' and path.startswith('/api/sessions/'):
            self.deleted = path.rsplit('/', 1)[-1]
            return 200, {'ok': True}
        if method == 'GET' and path.startswith('/api/sessions/'):
            with self.lock:
                running = self.running
            return 200, {'session': {'sid': 'sn1', 'running': running,
                                     'dead': False}}
        if method == 'POST' and path.endswith('/prompt'):
            text = str((payload or {}).get('text') or '')
            with self.lock:
                self.prompts.append(text)
                self.promptPaths.append(path)
                code = self.promptPlan.pop(0) if self.promptPlan else 202
            if code == 409:
                return 409, {'error': '会话正在执行，请稍候'}
            if code == 410:
                return 410, {'error': '进程已回收，请用 sessionId 重新接续'}
            return 202, {'accepted': True}
        if method == 'POST' and path.endswith('/permission'):
            with self.lock:
                self.permissions.append(
                    (str((payload or {}).get('requestId') or ''),
                     str((payload or {}).get('optionId') or '')))
            return 200, {'ok': True}
        if method == 'POST' and path.endswith('/cancel'):
            with self.lock:
                self.cancels += 1
            return 200, {'ok': True}
        return 404, {'error': 'not found: %s %s' % (method, path)}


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
    monkeypatch.setattr(nodesMod, '_healthModels',
                        {'at': time.monotonic(), 'data': {}})
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    return SimpleNamespace(client=app.test_client(), repo=repo, tmp=tmp_path)


def startResume(env, monkeypatch, fake, firstMessage=FOLLOWUP, kimiSession='',
                sessionId=''):
    """建任务 + 用真 RemoteAcpClient（product 的 on_status 接线）起 resume
    会话线程。返回 (task, holder)。kimiSession：给卡预置 kimiSessionId
    （clearOrphanTurn 的孤儿回合探测要用，反馈 25ce93fe）。"""
    resp = env.client.post('/api/tasks', headers=H,
                           data=json.dumps({'prompt': '做点事'}),
                           content_type='application/json')
    tid = resp.get_json()['task']['id']
    with env.repo.lock:
        task = env.repo.get(tid)
        if kimiSession:
            task['kimiSessionId'] = kimiSession
        if sessionId:
            task['sessionId'] = sessionId
        if kimiSession or sessionId:
            env.repo.save()
    holder = {}
    monkeypatch.setattr(nodesMod, 'findNode',
                        lambda name: {'name': name, 'url': 'http://fake'})
    monkeypatch.setattr(nodesMod, 'nodeRequest', fake.request)
    monkeypatch.setattr(nodesMod.RemoteAcpClient, '_streamLoop',
                        lambda self: None)

    def factory(cwd, on_update=None, on_permission=None, mode='auto',
                prompt_timeout=0):
        client = nodesMod.RemoteAcpClient(
            cwd=cwd, on_update=on_update, on_permission=on_permission,
            mode=mode, prompt_timeout=prompt_timeout, node='fake-node',
            on_status=agent_busy.taskStatusEmitter(task))
        holder['client'] = client
        return client

    threading.Thread(target=runner._sessionThread,
                     args=(task, [], True, firstMessage),
                     kwargs={'clientFactory': factory}, daemon=True).start()
    return task, holder


def waitStatus(task, want, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with store.repo.lock:
            if task.get('status') == want:
                return True
        time.sleep(0.05)
    return False


def waitFor(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def eventTexts(task, etype):
    with store.repo.lock:
        return [e.get('text') or '' for e in task.get('events') or []
                if e.get('type') == etype]


def eventTypes(task):
    with store.repo.lock:
        return [e.get('type') for e in task.get('events') or []]


def pushTurnEnd(client, stopReason='end_turn'):
    """模拟事件流线程推来一个回合的结束事件。"""
    client._handleEvent({'type': 'turn_end', 'stopReason': stopReason,
                         'seq': int(time.time() * 1000) % 100000})


def waitBusyStatus(task):
    return waitFor(lambda: any('节点上一轮仍在执行' in t
                               for t in eventTexts(task, 'status')))


# ---- 409 + running：等旧回合结束再投 ----

def test_resume_busy_waits_old_turn_then_delivers(env, monkeypatch):
    """M7 语义：撞忙先打断残留回合（有界等待），旧回合结束后投递新消息。"""
    monkeypatch.setattr(task_wake, 'RESUME_BUSY_WAIT_SEC', 1)
    fake = FakeNode()
    fake.promptPlan = [202]                # prelude 清场后首轮直接投进
    task, holder = startResume(env, monkeypatch, fake)
    assert waitBusyStatus(task)
    # 等待期间旧回合的 live 事件照常落卡（不当回放丢掉）
    holder['client']._handleEvent({
        'type': 'update', 'seq': 2,
        'update': {'sessionUpdate': 'agent_message_chunk',
                   'content': {'type': 'text', 'text': '旧回合残响'}}})
    fake.running = False                   # 旧回合结束：prelude 有界等待返回
    pushTurnEnd(holder['client'])
    assert waitFor(lambda: len(fake.prompts) >= 1, timeout=30), \
        'prelude 返回后应投递新消息 (status=%s, error=%s, prompts=%r)' \
        % (task.get('status'), task.get('error'), fake.prompts)
    pushTurnEnd(holder['client'])          # 新回合结束
    assert waitStatus(task, 'waiting'), '投递完成应回 waiting（不是 failed）'
    assert fake.prompts == [FOLLOWUP], '投的就是新消息'
    assert 'error' not in eventTypes(task)
    assert any('旧回合残响' in t for t in eventTexts(task, 'assistant')), \
        '等待期间旧回合的 live 事件不得被丢掉'
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)


def test_retry_not_released_by_stale_turn_end(env, monkeypatch):
    """stale turn_end 不放行新回合：prompt() 首发前清 _turnEvent，
    迟到的旧结束信号只会被丢弃，新回合按自己的 turn_end 收轮。"""
    monkeypatch.setattr(task_wake, 'RESUME_BUSY_WAIT_SEC', 1)
    fake = FakeNode()
    fake.promptPlan = [202]
    task, holder = startResume(env, monkeypatch, fake)
    assert waitBusyStatus(task)
    fake.running = False
    pushTurnEnd(holder['client'])          # 旧回合结束（prelude 返回信号）
    assert waitFor(lambda: len(fake.prompts) >= 1), '应投递'
    time.sleep(0.3)                        # 留给可能迟到的旧 turn_end 窗口
    with env.repo.lock:
        assert task.get('status') == 'running', '新回合不应被旧 turn_end 放行'
    pushTurnEnd(holder['client'])          # 新回合真正结束
    assert waitStatus(task, 'waiting')
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)


# ---- cancel 无效（running 恒真）：有界等待后仍尝试投递 ----

def test_resume_busy_deadline_still_delivers_when_turn_ends(env, monkeypatch):
    monkeypatch.setattr(task_wake, 'RESUME_BUSY_WAIT_SEC', 1)
    fake = FakeNode()
    fake.promptPlan = [409, 409, 202]
    task, holder = startResume(env, monkeypatch, fake)
    assert waitBusyStatus(task)
    assert waitFor(lambda: any('仍尝试投递' in t
                               for t in eventTexts(task, 'status'))), \
        '有界等待到期应仍尝试投递'
    fake.running = False                   # 旧回合结束：busy-wait 放行
    pushTurnEnd(holder['client'])
    assert waitFor(lambda: len(fake.prompts) >= 1), '到期后第一次 POST'
    assert waitFor(lambda: len(fake.prompts) >= 3), '409 重投后投进'
    pushTurnEnd(holder['client'])
    assert waitStatus(task, 'waiting'), '最终投进应回 waiting'
    assert 'error' not in eventTypes(task)
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)


def test_resume_busy_not_running_409_retries_with_node_text(env, monkeypatch):
    """running 为假却仍 409（调查 §7.2 不明例同形）：按 2 秒间隔重投，
    BUSY_RETRY_MAX 次耗尽才失败，并带上节点返回的原文。"""
    fake = FakeNode()
    fake.running = False
    fake.promptPlan = [409, 409, 409, 409]   # 首发 + BUSY_RETRY_MAX 次重投
    task, holder = startResume(env, monkeypatch, fake)
    assert waitFor(lambda: len(fake.prompts) >= 4), '409 按 2 秒间隔重投'
    assert waitStatus(task, 'failed', timeout=30), '重投耗尽仍 409 才失败'
    with env.repo.lock:
        err = task.get('error') or ''
    assert '远端会话持续繁忙' in err and '会话正在执行' in err, \
        'error 须带节点返回原文: %s' % err


# ---- 等待中 close：不能卡住 ----

def test_close_during_busy_wait_lands_quickly(env, monkeypatch):
    """close 不能无限卡在续接等待上：M7 prelude 的有界等待（1s）+ busy-wait
    的强制收尾（closeTaskCore 约 10s 超时强杀）之后必须落地。"""
    monkeypatch.setattr(task_wake, 'RESUME_BUSY_WAIT_SEC', 1)
    fake = FakeNode()
    fake.promptPlan = [409]                # 重投永不发生（先被 close 打断）
    task, holder = startResume(env, monkeypatch, fake)
    assert waitBusyStatus(task)
    t0 = time.monotonic()
    resp = env.client.post('/api/tasks/%s/close' % task['id'], headers=H)
    elapsed = time.monotonic() - t0
    assert resp.status_code == 200
    assert elapsed < 15, 'close 不能无限卡在续接等待上（%.1fs）' % elapsed
    assert waitFor(lambda: task.get('status') in ('closed', 'cancelled'),
                   timeout=5), task.get('status')
    assert fake.cancels >= 1, 'close 路径应调过 cancel'


# ---- 等待期间旧回合的 live 审批：挂起、批准、再投 ----

def test_live_permission_during_busy_wait_suspends_and_approves(env,
                                                                monkeypatch):
    fake = FakeNode()
    fake.promptPlan = [409, 202]
    task, holder = startResume(env, monkeypatch, fake)
    assert waitBusyStatus(task)
    # 事件流线程推来一条 live 审批（独立线程里挂起等决策）
    def streamPerm():
        holder['client']._handleEvent({
            'type': 'permission_request', 'requestId': '7',
            'title': 'Bash', 'callId': 'c1',
            'args': '{"command": "echo x"}', 'paths': [],
            'options': [{'optionId': 'allow-1', 'name': '允许',
                         'kind': 'allow_once'}], 'seq': 3})
    t = threading.Thread(target=streamPerm, daemon=True)
    t.start()
    assert waitFor(lambda: bool(task.get('pendingPermission'))), '审批应挂起'
    assert task.get('pendingPermission') == '7'
    perm = env.client.post('/api/tasks/%s/permission' % task['id'], headers=H,
                           data=json.dumps({'requestId': '7',
                                            'optionId': 'allow-1'}),
                           content_type='application/json')
    assert perm.status_code == 200
    t.join(5)
    assert ('7', 'allow-1') in fake.permissions, '批准应到达节点'
    # 批准后旧回合结束 → 重投 → 新回合结束 → waiting
    fake.running = False
    pushTurnEnd(holder['client'])
    assert waitFor(lambda: len(fake.prompts) >= 2)
    pushTurnEnd(holder['client'])
    assert waitStatus(task, 'waiting')
    assert fake.prompts[1] == FOLLOWUP
    types = eventTypes(task)
    assert 'permission_request' in types and 'permission_result' in types
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)


# ---- 问题 2 产品根因回归：并发 save 互撞 / 读盘被误判无状态 ----

def test_concurrent_saves_never_collide(tmp_path):
    """并发 save 曾共用同一 .tmp、并发 os.replace 同一目标，大量 WinError
    5/32 静默丢持久化（线上 160 次 save tasks failed 与重启续接读不到积压
    队列的同源根因）：修后零失败、盘上状态完整、不留临时文件。"""
    from modules.tasks_store import TaskRepository
    repo = TaskRepository(str(tmp_path / 'tasks.json'), str(tmp_path / 'logs'))
    for i in range(50):
        repo.put({'id': 't%02d' % i, 'status': 'waiting', 'events': [],
                  'seq': 0, 'x': 'y' * 200})

    caught = []

    class _H(logging.Handler):
        def emit(self, record):
            caught.append(record.getMessage())

    handler = _H()
    log = logging.getLogger('tasks')
    log.addHandler(handler)
    log.setLevel(logging.WARNING)
    try:
        def worker():
            for _ in range(60):
                repo.save()
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        log.removeHandler(handler)
    fails = [m for m in caught if 'save tasks failed' in m]
    # 批 PS2 追件：os.replace 的 PermissionError（WinError 5/32，安全软件/
    # 索引器对目标的瞬间占用）已在 store_io 按 20/40/80/160ms 退避重试 4 次
    # ——瞬时占用不再变成失败，这里恢复零失败（另一批曾因此放宽到 ≤2 次）
    assert not fails, '并发 save 零失败: %s' % fails[:2]
    data = json.loads((tmp_path / 'tasks.json').read_text(encoding='utf-8'))
    assert len(data) == 50, '盘上状态完整'
    leftovers = [p.name for p in tmp_path.iterdir()
                 if p.name.startswith('.tasks-')]
    assert leftovers == [], '不留临时文件: %s' % leftovers


def test_load_snapshot_tolerates_missing_and_corrupt(tmp_path):
    """读盘把瞬时共享冲突/锁冲突当"无状态"会在启动时丢全部任务：文件真
    缺失/内容损坏才按空处理（store_io.loadSnapshot）。"""
    from modules import store_io
    path = tmp_path / 'tasks.json'
    assert store_io.loadSnapshot(str(path)) == {}
    path.write_text('{not json', encoding='utf-8')
    assert store_io.loadSnapshot(str(path)) == {}
    path.write_text('{"a": 1}', encoding='utf-8')
    assert store_io.loadSnapshot(str(path)) == {'a': 1}



def test_resume_clears_ended_at(env, monkeypatch):
    """反馈 3c0477ff：续接 failed 任务后 endedAt 清零——依赖它判断「任务
    已结束」的客户端（主管驱动/看板）才不会漏掉续接任务的审批。"""
    monkeypatch.setattr(task_wake, 'RESUME_BUSY_WAIT_SEC', 1)
    fake = FakeNode()
    fake.promptPlan = [202]
    resp = env.client.post('/api/tasks', headers=H,
                           data=json.dumps({'prompt': '做点事'}),
                           content_type='application/json')
    tid = resp.get_json()['task']['id']
    monkeypatch.setattr(nodesMod, 'findNode',
                        lambda name: {'name': name, 'url': 'http://fake'})
    monkeypatch.setattr(nodesMod, 'nodeRequest', fake.request)
    monkeypatch.setattr(nodesMod.RemoteAcpClient, '_streamLoop',
                        lambda self: None)
    with env.repo.lock:
        task = env.repo.get(tid)
        task['status'] = 'failed'
        task['error'] = '远端会话创建失败(400)：会话加载超时'
        task['endedAt'] = 1795997000.0
        task['sessionId'] = 'session_' + 'a' * 32
        env.repo.save()
    # 无 live agent 的 failed 任务发消息 → deliverMessage 的续接分支
    payload, code = tasks_api.deliverMessage(env.repo.get(tid), FOLLOWUP,
                                             by='测试')
    assert code in (200, 202), payload
    assert waitStatus(env.repo.get(tid), 'running')
    with env.repo.lock:
        resumed = env.repo.get(tid)
    assert resumed.get('endedAt') == 0, '续接后 endedAt 必须清零'
    assert resumed.get('status') == 'running'
    env.client.post('/api/tasks/%s/close' % tid, headers=H)


def test_resume_clears_orphan_turn_on_node(env, monkeypatch):
    """反馈 25ce93fe：续接前清掉节点上的孤儿回合。

    hub 重启后节点侧重启前的 turn 还在跑（可能卡在随旧 hub 死掉的审批），
    新会话 attach 上去一直「上一轮仍在执行」直到持续忙失败。续接 = hub
    没有在飞回合，节点上还跑着的定义上就是孤儿——先杀再接。
    """
    monkeypatch.setattr(task_wake, 'RESUME_BUSY_WAIT_SEC', 1)
    fake = FakeNode()
    fake.promptPlan = [202]
    # fork 接回后的形状：kimiSessionId 是原始会话，节点上活着的却是 fork
    # 副本（sessionId）——只按 kimiSessionId 找会永远匹配不到（反馈 a50d0200）
    task, _holder = startResume(env, monkeypatch, fake, kimiSession='k-original',
                                sessionId='k1')
    assert waitFor(lambda: fake.deleted), '续接前应杀掉节点上的孤儿回合'
    assert fake.deleted == 'k1', '杀的应是节点上活着的 fork 副本'
    assert waitFor(lambda: len(fake.prompts) >= 1), '杀完应照常投递'
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)


def test_turn_end_ignored_while_node_still_running(env, monkeypatch):
    """反馈 2122234d：节点还在跑时收到的 turn_end 是旧回合残响——不能
    放行本轮（否则静默误判 + 追发 + 旧回合审批被判孤儿自动拒）。"""
    monkeypatch.setattr(task_wake, 'RESUME_BUSY_WAIT_SEC', 1)
    fake = FakeNode()
    fake.promptPlan = [202]
    fake.running = True
    task, holder = startResume(env, monkeypatch, fake)
    assert waitFor(lambda: len(fake.prompts) >= 1), 'prelude 后应投递'
    pushTurnEnd(holder['client'])          # 残响结束事件，节点仍 running
    time.sleep(0.2 + agent_busy.TURN_END_CONFIRM
               * agent_busy.TURN_END_CONFIRM_SEC + 0.5)
    with env.repo.lock:
        assert task.get('status') == 'running', \
            '节点还在跑，不得把残响 turn_end 当成本轮结束'
    fake.running = False                   # 旧回合真正结束
    pushTurnEnd(holder['client'])
    assert waitStatus(task, 'waiting')
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)


# ---- 反馈 3e620007②：410 自动接续保真 + kimiSessionId 回填 ----

class _StubClient:
    __test__ = False

    def __init__(self, cwd, on_update=None, on_permission=None,
                 mode='auto', prompt_timeout=0):
        self.mcp_servers = None
        self.expects = ''
        self.on_result = None
        self.stderr_lines = []
        self.replayCount = 0

    def start(self, session_id=None):
        self.started = session_id
        return 'session_new'

    def prompt(self, text, timeout=None):
        return {'stopReason': 'end_turn'}

    def close(self):
        pass


def test_new_task_backfills_kimi_session_id(env):
    """新任务会话建立后 kimiSessionId 回填为实际会话 id（详情/摘要可见）。"""
    resp = env.client.post('/api/tasks', headers=H,
                           data=json.dumps({'prompt': '干活'}),
                           content_type='application/json')
    tid = resp.get_json()['task']['id']
    with env.repo.lock:
        task = env.repo.get(tid)
    th = threading.Thread(target=runner._sessionThread, args=(task, []),
                          kwargs={'clientFactory': _StubClient}, daemon=True)
    th.start()
    assert waitStatus(task, 'waiting')
    with env.repo.lock:
        saved = env.repo.get(tid)
    assert saved['sessionId'] == 'session_new'
    assert saved['kimiSessionId'] == 'session_new'
    assert saved['kimiSessionFork'] is False
    detail = env.client.get('/api/tasks/%s' % tid,
                            headers=H).get_json()['task']
    assert detail['sessionId'] == 'session_new'
    assert detail['kimiSessionId'] == 'session_new'
    rows = env.client.get('/api/tasks', headers=H).get_json()['tasks']
    row = [t for t in rows if t.get('id') == tid][0]
    assert row['kimiSessionId'] == 'session_new'
    env.repo.agentOf(tid)['queue'].put({'type': 'close'})
    th.join(5)


def test_summary_kimi_session_id_falls_back_to_session_id(env):
    """存量任务（旧版本只写了 sessionId）在摘要里也拿得到 kimiSessionId。"""
    with env.repo.lock:
        env.repo.put({'id': 'legacy1', 'title': '老任务', 'status': 'waiting',
                      'prompt': '', 'workspace': '', 'events': [], 'seq': 0,
                      'createdAt': 1, 'sessionId': 'session_old'})
    item = [t for t in env.client.get('/api/tasks', headers=H).get_json()['tasks']
            if t.get('id') == 'legacy1'][0]
    assert item['kimiSessionId'] == 'session_old'
    detail = env.client.get('/api/tasks/legacy1',
                            headers=H).get_json()['task']
    assert detail['kimiSessionId'] == 'session_old'


def _remoteTask(env, monkeypatch, body):
    monkeypatch.setattr(nodesMod, 'findNode',
                        lambda name: {'name': name, 'url': 'http://fake',
                                      'models': [], 'model': ''})
    monkeypatch.setattr(nodesMod, 'findFederationMember', lambda name: None)
    resp = env.client.post('/api/tasks', headers=H, data=json.dumps(body),
                           content_type='application/json')
    assert resp.status_code == 202, resp.get_json()
    tid = resp.get_json()['task']['id']
    with env.repo.lock:
        return env.repo.get(tid)


def _sid(n):
    return 'session_' + n * 8 + '-' + n * 4 + '-' + n * 4 + '-' + n * 4 + '-' + n * 12


def test_explicit_fork_takeover_keeps_ids(env, monkeypatch):
    """显式 fork 接手：kimiSessionId=原始会话，sessionId=fork 副本。"""
    orig, forkId = _sid('a'), _sid('b')
    task = _remoteTask(env, monkeypatch, {
        'prompt': '接手', 'node': 'ai-xmyz', 'cwd': '/mnt/x',
        'kimiSessionId': orig, 'fork': True})
    assert task['kimiSessionId'] == orig
    assert task['sessionId'] == '' and task['kimiSessionFork'] is True
    fake = FakeNode()
    fake.createKid = forkId
    monkeypatch.setattr(nodesMod, 'nodeRequest', fake.request)
    monkeypatch.setattr(nodesMod.RemoteAcpClient, '_streamLoop',
                        lambda self: None)
    th = threading.Thread(
        target=runner._sessionThread, args=(task, []),
        kwargs={'clientFactory': nodesMod.clientFactoryFor(task)},
        daemon=True)
    th.start()
    assert waitFor(lambda: len(fake.createCalls) >= 1)
    assert fake.createCalls[0]['kimiSessionId'] == orig
    assert fake.createCalls[0]['fork'] is True
    assert waitFor(lambda: len(fake.prompts) >= 1)
    fake.running = False
    pushTurnEnd(env.repo.agentOf(task['id'])['client'])
    assert waitStatus(task, 'waiting')
    with env.repo.lock:
        saved = env.repo.get(task['id'])
    assert saved['kimiSessionId'] == orig
    assert saved['sessionId'] == forkId
    assert saved['kimiSessionFork'] is True
    detail = env.client.get('/api/tasks/%s' % task['id'],
                            headers=H).get_json()['task']
    assert detail['kimiSessionId'] == orig
    assert detail['sessionId'] == forkId
    client = nodesMod.remoteClientFactory(saved)(cwd='/mnt/x')
    assert client.kimi_session_id == orig and client.fork is True
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)


def test_resume_backfilled_task_loads_without_refork(env, monkeypatch):
    """回填后重启续接：携带当前 sessionId + fork=False 走 load，不重复 fork。"""
    sid = _sid('c')
    task = _remoteTask(env, monkeypatch, {
        'prompt': '干活', 'node': 'ai-xmyz', 'cwd': '/mnt/x'})
    with env.repo.lock:
        task['sessionId'] = sid
        task['kimiSessionId'] = sid
        task['kimiSessionFork'] = False
        task['status'] = 'waiting'
        task['resume'] = True
        env.repo.save()
    fake = FakeNode()
    fake.createKid = sid
    fake.running = False
    monkeypatch.setattr(nodesMod, 'nodeRequest', fake.request)
    monkeypatch.setattr(nodesMod.RemoteAcpClient, '_streamLoop',
                        lambda self: None)
    th = threading.Thread(
        target=runner._sessionThread, args=(task, [], True, '续聊'),
        kwargs={'clientFactory': nodesMod.clientFactoryFor(task)},
        daemon=True)
    th.start()
    assert waitFor(lambda: len(fake.createCalls) >= 1)
    payload = fake.createCalls[0]
    assert payload['sessionId'] == sid
    assert payload['kimiSessionId'] == sid
    assert payload['fork'] is False
    assert waitFor(lambda: len(fake.prompts) >= 1)
    pushTurnEnd(env.repo.agentOf(task['id'])['client'])
    assert waitStatus(task, 'waiting')
    with env.repo.lock:
        saved = env.repo.get(task['id'])
    assert saved['sessionId'] == sid
    assert saved['kimiSessionId'] == sid
    assert saved['kimiSessionFork'] is False
    detail = env.client.get('/api/tasks/%s' % task['id'],
                            headers=H).get_json()['task']
    assert detail['kimiSessionId'] == sid
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)


def test_auto_reattach_keeps_expects_and_submit_result(env, monkeypatch):
    """本轮 prompt 410 → 自动接续 payload 保留 expects/mcpServers/fork=False，
    重试后 submit_result 仍能校验落库。"""
    task = _remoteTask(env, monkeypatch, {
        'prompt': '干活', 'expects': 'impl', 'node': 'ai-xmyz',
        'cwd': '/mnt/x'})
    fake = FakeNode()
    fake.promptPlan = [410, 202]
    fake.running = False
    monkeypatch.setattr(nodesMod, 'nodeRequest', fake.request)
    monkeypatch.setattr(nodesMod.RemoteAcpClient, '_streamLoop',
                        lambda self: None)
    th = threading.Thread(
        target=runner._sessionThread, args=(task, []),
        kwargs={'clientFactory': nodesMod.clientFactoryFor(task)},
        daemon=True)
    th.start()
    assert waitFor(lambda: len(fake.promptPaths) >= 2)
    assert fake.promptPaths[0] == '/api/sessions/sn1/prompt'
    assert fake.promptPaths[1] == '/api/sessions/sn2/prompt'
    payload = fake.createCalls[1]
    assert payload['fork'] is False
    assert payload['sessionId'] == 'k1'
    assert payload['expects'] == 'impl'
    assert payload['title'] == task.get('title')
    assert payload['mcpServers'], '自动接续后仍须带 submit_result 注入'
    client = env.repo.agentOf(task['id'])['client']
    client._handleEvent({'type': 'result', 'rid': 'r1', 'result': {
        'summary': '交付', 'commit': 'abc1234',
        'tests': {'passed': 1, 'failed': 0, 'skipped': 0}}})
    pushTurnEnd(client)
    assert waitStatus(task, 'waiting')
    with env.repo.lock:
        saved = env.repo.get(task['id'])
    assert (saved.get('result') or {}).get('commit') == 'abc1234'
    detail = env.client.get('/api/tasks/%s' % task['id'],
                            headers=H).get_json()['task']
    assert detail['result']['commit'] == 'abc1234'
    env.client.post('/api/tasks/%s/close' % task['id'], headers=H)
