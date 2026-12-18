# -*- coding: utf-8 -*-
"""批次 NODE-SPLIT：front/worker 拆分的专项测试（注册表层）。

覆盖：
  A. worker_main._adopt——fork→load 序列、workDir 优先、fork=False 接管、
     fork 失败归类（从 test_r47/test_task_result_inject 迁移，意图不变）；
  B. node_front.WorkerRegistry——create spawn/就绪/失败/超时、活 worker 复用、
     死 worker 转 husk、deleteByAny（从 test_r45a 迁移）。
HTTP 面（front_http）的路由/认证/代理映射在 test_node_front_http.py。
"""
import os
import sys
from types import SimpleNamespace

import pytest

NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'agent_node')


@pytest.fixture(autouse=True)
def _nodePath():
    """测试期间挂 sys.path，用完即还（勿退化成模块级 insert——会污染
    同进程其它测试对 agent_node 的包导入）。"""
    sys.path.insert(0, NODE_DIR)
    yield
    try:
        sys.path.remove(NODE_DIR)
    except ValueError:
        pass


class _StubSession:
    """替身 AcpSession：记录 start 的入参，不碰真 kimi。"""

    def __init__(self, sid, cwd, mode, kimi_bin, title='', model=''):
        self.sid = sid
        self.cwd = cwd
        self.kimi_session_id = None
        self.stderr_lines = []
        from acp_session import Ring
        self.ring = Ring()

    def start(self, resume_session_id=None, mcp_servers=None):
        self.started = (resume_session_id, mcp_servers)
        self.kimi_session_id = resume_session_id

    def stop(self):
        pass

    def meta(self):
        return {'sid': self.sid, 'kimiSessionId': self.kimi_session_id}


def _state():
    import worker_main
    return worker_main._State()


# ---------------------------------------------------------------- A. worker

def test_worker_adopt_forks_then_loads(tmp_path, monkeypatch):
    """fork=True：先 fork 再 load fork 出来的 id；workDir 查不到时用任务 cwd。"""
    import worker_main
    forks = []
    monkeypatch.setattr(worker_main, 'forkKimiSession',
                        lambda bin_, sid, cwd=None: (forks.append((bin_, sid, cwd))
                                                     or 'session_forked-1'))
    monkeypatch.setattr(worker_main, 'kimiSessionWorkDir', lambda bin_, sid: '')
    s = _StubSession('s1', '/mnt/x', 'auto', 'kimi')
    st = _state()
    worker_main._adopt(s, {'kimiSessionId': 'session_' + 'b' * 32,
                           'fork': True}, 'kimi', st)
    assert forks == [('kimi', 'session_' + 'b' * 32, '/mnt/x')]
    assert s.started[0] == 'session_forked-1'
    assert st.ready and not st.failed


def test_worker_adopt_fork_failure_marks_kind_fork(tmp_path, monkeypatch):
    """fork 失败（会话被占用）：不 start，归类 kind=fork（front 映射 400）。"""
    import worker_main

    def badFork(bin_, sid, cwd=None):
        raise RuntimeError('This session is in use')
    monkeypatch.setattr(worker_main, 'forkKimiSession', badFork)
    monkeypatch.setattr(worker_main, 'kimiSessionWorkDir', lambda bin_, sid: '')
    s = _StubSession('s1', '/mnt/x', 'auto', 'kimi')
    st = _state()
    worker_main._adopt(s, {'kimiSessionId': 'session_' + 'c' * 32,
                           'fork': True}, 'kimi', st)
    assert st.failed and st.kind == 'fork' and 'in use' in st.error
    assert not hasattr(s, 'started')      # 没有走到 start


def test_worker_adopt_uses_session_workdir(tmp_path, monkeypatch):
    """任务 cwd ≠ 会话 workDir：以 workDir 为准（kimi 按工作目录归属会话）。"""
    import worker_main
    calls = {'workdir': [], 'fork': []}
    monkeypatch.setattr(worker_main, 'kimiSessionWorkDir',
                        lambda b, sid: (calls['workdir'].append(sid)
                                        or '/home/yinglin/proj'))
    monkeypatch.setattr(worker_main, 'forkKimiSession',
                        lambda b, sid, cwd=None: (calls['fork'].append((sid, cwd))
                                                  or 'session_forked-1'))
    s = _StubSession('s1', '/home/yinglin/other', 'auto', 'kimi')
    worker_main._adopt(s, {'kimiSessionId': 'session_' + 'd' * 32,
                           'fork': True}, 'kimi', _state())
    assert calls['fork'] == [('session_' + 'd' * 32, '/home/yinglin/proj')]
    assert s.cwd == '/home/yinglin/proj'


def test_worker_adopt_fork_false_takes_over_external(tmp_path, monkeypatch):
    """fork=False：不 fork，resume 直接用该 kimiSessionId，按 workDir load。"""
    import worker_main

    def failFork(b, sid, cwd=None):
        raise AssertionError('fork=False 不应 fork')
    external = 'session_12345678-1111-2222-3333-444444444444'
    monkeypatch.setattr(worker_main, 'forkKimiSession', failFork)
    monkeypatch.setattr(worker_main, 'kimiSessionWorkDir',
                        lambda b, sid: '/home/yinglin/proj' if sid == external
                        else '')
    s = _StubSession('s1', '/home/yinglin/other', 'auto', 'kimi')
    worker_main._adopt(s, {'kimiSessionId': external, 'fork': False},
                       'kimi', _state())
    assert s.cwd == '/home/yinglin/proj'
    assert s.started[0] == external


def test_worker_adopt_passes_mcp_to_start(tmp_path, monkeypatch):
    """spec.mcpServers 原样进 start（submit_result 注入的透传）。"""
    import worker_main
    monkeypatch.setattr(worker_main, 'kimiSessionWorkDir', lambda b, sid: '')
    s = _StubSession('s1', '/tmp', 'auto', 'kimi')
    servers = [{'type': 'http', 'name': 'deskport', 'url': 'http://h/api/mcp',
                'headers': [{'name': 'X-Deskport-Session-Token', 'value': 't'}]}]
    worker_main._adopt(s, {'kimiSessionId': '', 'fork': False,
                           'mcpServers': servers}, 'kimi', _state())
    assert s.started[1] == servers


# ---------------------------------------------------------------- B. front 注册表

def _registry(tmp_path):
    import node_front
    return node_front.WorkerRegistry('kimi', str(tmp_path / 'data'))


def test_front_create_spawns_worker_and_registers(tmp_path, monkeypatch):
    mgr = _registry(tmp_path)
    spawned = {}
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: spawned.update(sid=sid, spec=spec)
                        or SimpleNamespace(pid=4242))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {
                            'kimiSessionId': 'session_x', 'attachSeq': 5,
                            'replayCount': 2}))
    monkeypatch.setattr(mgr.pool, 'readPort',
                        lambda sid: {'port': 9999, 'codeStamp': 'abc'})
    h = mgr.create('/mnt/x', 'auto', 't', None, 'm')
    assert h.sid == spawned['sid'] and h.kimi_session_id == 'session_x'
    assert h.attachSeq == 5 and h.replayCount == 2
    entry = mgr.get(h.sid)
    assert entry['kimiSessionId'] == 'session_x' and not entry['archived']
    assert entry['worker']['pid'] == 4242
    # 落盘：sessions.json 可再加载
    mgr2 = _registry(tmp_path)
    assert mgr2.get(h.sid)['kimiSessionId'] == 'session_x'


def test_front_create_fork_failure_raises_original(tmp_path, monkeypatch):
    mgr = _registry(tmp_path)
    monkeypatch.setattr(mgr.pool, 'spawnWorker', lambda sid, spec: SimpleNamespace(pid=1))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (False, {'kind': 'fork',
                                                     'error': 'This session is in use'}))
    killed = {}
    monkeypatch.setattr(mgr.pool, 'killWorker', lambda sid: killed.update(sid=sid))
    with pytest.raises(RuntimeError) as e:
        mgr.create('/x', 'auto', '', None, '', kimi_session_id='session_' + 'c' * 32)
    assert 'in use' in str(e.value) and killed.get('sid')


def test_front_create_timeout_message(tmp_path, monkeypatch):
    """外层就绪超时报 worker 就绪超时，不再误报 60s 加载超时/建议 fork。"""
    mgr = _registry(tmp_path)
    monkeypatch.setattr(mgr.pool, 'spawnWorker', lambda sid, spec: SimpleNamespace(pid=1))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (False, {'kind': 'wait-timeout',
                                                          'error': 'worker 就绪超时'}))
    monkeypatch.setattr(mgr.pool, 'killWorker', lambda sid: None)
    with pytest.raises(RuntimeError) as e:
        mgr.create('/x', 'auto', '', None, '')
    assert 'worker 就绪超时（240s）' in str(e.value)
    assert 'fork 接手' not in str(e.value)


def test_front_create_reuses_live_worker(tmp_path, monkeypatch):
    """多端接手：活 worker 直接复用，不起新进程（旧 create 的同款分支）。"""
    mgr = _registry(tmp_path)
    kid = 'session_live-1'
    mgr._sessions['s-old'] = {'sid': 's-old', 'cwd': '/x', 'mode': 'auto',
                              'title': '', 'model': '', 'kimiSessionId': kid,
                              'createdAt': 1, 'lastActive': 1, 'running': False,
                              'dead': False, 'exitCode': None, 'seq': 0,
                              'archived': False, 'worker': {'port': 1}}
    monkeypatch.setattr(mgr.pool, 'workerAlive', lambda sid: {'port': 1})
    monkeypatch.setattr(mgr.pool, 'workerRequest',
                        lambda sid, m, p, timeout=30: (200, {'attachSeq': 7,
                                                             'replayCount': 1}))
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: (_ for _ in ()).throw(
                            AssertionError('活 worker 不应新起进程')))
    h = mgr.create('/x', 'auto', '', kid, '')
    assert h.sid == 's-old' and h.kimi_session_id == kid
def test_front_create_refuses_running_worker_reuse(tmp_path, monkeypatch):
    """反馈 e370809f：回合在跑的活 worker 不许接管，否则会话错位。"""
    mgr = _registry(tmp_path)
    kid = 'session_live-2'
    mgr._sessions['s-old'] = {'sid': 's-old', 'cwd': '/x', 'mode': 'auto',
                              'title': '', 'model': '', 'kimiSessionId': kid,
                              'createdAt': 1, 'lastActive': 1, 'running': True,
                              'dead': False, 'exitCode': None, 'seq': 0,
                              'archived': False, 'worker': {'port': 1}}
    monkeypatch.setattr(mgr.pool, 'workerAlive', lambda sid: {'port': 1})
    monkeypatch.setattr(mgr.pool, 'workerRequest',
                        lambda sid, m, p, timeout=30: (200, {'running': True,
                                                             'attachSeq': 7}))
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: (_ for _ in ()).throw(
                            AssertionError('忙 worker 不应新起进程')))
    with pytest.raises(RuntimeError) as e:
        mgr.create('/x', 'auto', '', kid, '')
    assert 'in use' in str(e.value)


def test_front_create_archives_dead_worker_entry(tmp_path, monkeypatch):
    """同 kimiSessionId 的旧登记项但 worker 已死：就地转 husk 再起新的。"""
    mgr = _registry(tmp_path)
    kid = 'session_dead-1'
    mgr._sessions['s-dead'] = {'sid': 's-dead', 'cwd': '/x', 'mode': 'auto',
                               'title': '', 'model': '', 'kimiSessionId': kid,
                               'createdAt': 1, 'lastActive': 1, 'running': True,
                               'dead': False, 'exitCode': None, 'seq': 0,
                               'archived': False, 'worker': {'port': 1}}
    monkeypatch.setattr(mgr.pool, 'workerAlive', lambda sid: None)
    monkeypatch.setattr(mgr.pool, 'spawnWorker', lambda sid, spec: SimpleNamespace(pid=9))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {'kimiSessionId': 'session_new',
                                                    'attachSeq': 0,
                                                    'replayCount': 0}))
    monkeypatch.setattr(mgr.pool, 'readPort', lambda sid: {'port': 2})
    h = mgr.create('/x', 'auto', '', kid, '')
    assert mgr._sessions['s-dead']['archived'] is True
    assert h.kimi_session_id == 'session_new' and h.sid != 's-dead'


def test_front_delete_by_kimi_session_id(tmp_path, monkeypatch):
    """web 重启后只有 kimiSessionId 也能终止会话（旧 test_r45a 同款）。"""
    mgr = _registry(tmp_path)
    mgr._sessions['s9'] = {'sid': 's9', 'cwd': '/x', 'mode': 'auto', 'title': '',
                           'model': '', 'kimiSessionId': 'kimi-xyz',
                           'createdAt': 1, 'lastActive': 1, 'running': False,
                           'dead': False, 'exitCode': None, 'seq': 0,
                           'archived': False, 'worker': {'port': 1}}
    killed = {}
    monkeypatch.setattr(mgr.pool, 'killWorker', lambda sid: killed.update(sid=sid))
    assert mgr.deleteByAny('kimi-xyz') is True
    assert killed.get('sid') == 's9'
    assert mgr.get('s9') is None
    assert mgr.deleteByAny('kimi-xyz') is False


def test_front_list_and_workers_summary(tmp_path, monkeypatch):
    mgr = _registry(tmp_path)
    mgr._sessions['a'] = {'sid': 'a', 'cwd': '/x', 'mode': 'auto', 'title': '',
                          'model': '', 'kimiSessionId': 'k1', 'createdAt': 5,
                          'lastActive': 5, 'running': False, 'dead': True,
                          'exitCode': None, 'seq': 0, 'archived': True,
                          'worker': None}
    mgr._sessions['b'] = {'sid': 'b', 'cwd': '/x', 'mode': 'auto', 'title': '',
                          'model': '', 'kimiSessionId': 'k2', 'createdAt': 6,
                          'lastActive': 6, 'running': True, 'dead': False,
                          'exitCode': None, 'seq': 3, 'archived': False,
                          'worker': {'port': 7}}
    monkeypatch.setattr(mgr.pool, 'readPort', lambda sid: {'port': 7,
                                                       'codeStamp': 'st1'})
    monkeypatch.setattr(mgr.pool, 'workerRequest',
                        lambda sid, m, p, timeout=30: (200, {'running': True,
                                                             'dead': False,
                                                             'seq': 3,
                                                             'lastActive': 66,
                                                             'mode': 'plan'}))
    out = {s['sid']: s for s in mgr.list()}
    assert out['a']['archived'] is True and out['b']['running'] is True
    assert out['b']['mode'] == 'plan' and mgr.get('b')['mode'] == 'plan'
    summary = mgr.workersSummary()
    assert summary == {'total': 1, 'alive': 1, 'codeStamps': {'st1': 1}}


def _seed(mgr, sid, kid, archived=True):
    mgr._sessions[sid] = {'sid': sid, 'cwd': '/x', 'mode': 'auto', 'title': '',
                          'model': '', 'kimiSessionId': kid, 'createdAt': 1,
                          'lastActive': 1, 'running': False, 'dead': True,
                          'exitCode': None, 'seq': 0, 'archived': archived,
                          'worker': {'port': 7, 'pid': 1, 'codeStamp': 'st'}}


def test_adopt_live_workers_revives_on_front_restart(tmp_path, monkeypatch):
    """front 重启贴回活 worker（拆分生命线的另一半）：ping 通的 husk 翻活。"""
    mgr = _registry(tmp_path)
    _seed(mgr, 's-live', 'k-live')
    _seed(mgr, 's-dead', 'k-dead')
    monkeypatch.setattr(mgr.pool, 'readPort',
                        lambda sid: {'port': 7} if sid == 's-live' else None)
    monkeypatch.setattr(mgr.pool, 'workerRequest',
                        lambda sid, m, p, body=None, timeout=30:
                        (200, {'running': True, 'dead': False, 'seq': 9,
                               'lastActive': 99}))
    revived = mgr.adoptLiveWorkers()
    assert revived == 1
    live = mgr.get('s-live')
    assert live['archived'] is False and live['running'] is True         and live['seq'] == 9
    assert mgr.get('s-dead')['archived'] is True   # ping 不通保持 husk


def test_adopt_skips_when_worker_request_fails(tmp_path, monkeypatch):
    """worker 探活抛异常（连接被拒等）：保持 husk，不炸启动。"""
    mgr = _registry(tmp_path)
    _seed(mgr, 's-x', 'k-x')

    def boom(sid, m, p, body=None, timeout=30):
        raise OSError('refused')
    monkeypatch.setattr(mgr.pool, 'readPort', lambda sid: {'port': 7})
    monkeypatch.setattr(mgr.pool, 'workerRequest', boom)
    assert mgr.adoptLiveWorkers() == 0
    assert mgr.get('s-x')['archived'] is True


# ---------------------------------------------------------------- C. worker 回收

def test_kill_by_pid_takes_down_process_group(monkeypatch):
    """杀 worker 必须杀整个进程组（反馈 bb9c2eba：孤儿 kimi 继续持锁）。

    worker 是组头（spawnWorker 的 start_new_session）：单杀 pid 会留下它
    拉起的 kimi 子进程，下一次 create 撞「会话加载超时：可能正被其他 Kimi
    进程占用」，同一工作树叠出两个 worker。Linux 走 killpg；组已空（组头
    先退）退回单杀；Windows 走 taskkill /T。
    """
    from types import SimpleNamespace as NS

    import worker_pool
    killed = []
    fake_os = NS(name='posix',
                 killpg=lambda pgid, sig: killed.append(('pg', pgid, sig)),
                 kill=lambda pid, sig: killed.append(('p', pid, sig)))
    monkeypatch.setattr(worker_pool, 'os', fake_os)
    worker_pool.WorkerPool._killByPid(4242)
    assert killed == [('pg', 4242, 9)]

    killed.clear()

    def gone(pgid, sig):
        killed.append(('pg', pgid, sig))
        raise ProcessLookupError()

    fake_os.killpg = gone
    worker_pool.WorkerPool._killByPid(4243)
    assert killed == [('pg', 4243, 9), ('p', 4243, 9)]

    killed.clear()
    runs = []
    fake_os.name = 'nt'
    monkeypatch.setattr(worker_pool.subprocess, 'run',
                        lambda cmd, **kw: runs.append(cmd))
    worker_pool.WorkerPool._killByPid(4244)
    assert runs == [['taskkill', '/PID', '4244', '/F', '/T']]


def test_front_create_mcp_key_stable_across_workers(tmp_path, monkeypatch):
    """反馈 2fe63903：换 worker 不换 MCP URL 键——kimi 的 session/load
    只在 URL 与建会话一致时保留工具（实测：换 URL 即丢 submit_result）。"""
    mgr = _registry(tmp_path)
    _seed(mgr, 's-old', 'K')          # 旧 worker 已死成 husk
    specs = []
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: specs.append(spec)
                        or SimpleNamespace(pid=1))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {'kimiSessionId': 'K2'}))
    monkeypatch.setattr(mgr.pool, 'readPort', lambda sid: {'port': 2})
    mgr.create('/x', 'auto', '', None, '', kimi_session_id='K',
               mcp_servers=[{'type': 'http', 'name': 'deskport',
                             'url': 'http://hub/api/mcp', 'headers': []}])
    url = specs[0]['mcpServers'][0]['url']
    assert '/api/sessions/s-old/mcp' in url, url
    assert mgr.get(specs[0]['sid'])['mcpKey'] == 's-old'
