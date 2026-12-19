# -*- coding: utf-8 -*-
"""反馈 a9374d9b：重启后 resume 必须尊重 fork，陈旧审批 404 不是任务错误。"""
import os
import sys
from types import SimpleNamespace

import pytest

NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'agent_node')


@pytest.fixture(autouse=True)
def _nodePath():
    sys.path.insert(0, NODE_DIR)
    yield
    try:
        sys.path.remove(NODE_DIR)
    except ValueError:
        pass


def _registry(tmp_path):
    import node_front
    return node_front.WorkerRegistry('kimi', str(tmp_path / 'data'))


def test_resume_loads_current_without_refork_when_worker_dead(tmp_path, monkeypatch):
    """反馈 3e620007：续接当前会话（带 sessionId）只 load 不 fork。

    旧契约沿用首次接手 fork=True 导致每次重启/续接再复制一份副本；新契约
    把 fork 限定在首次接手 kimiSessionId（无 sessionId）时生效。
    """
    mgr = _registry(tmp_path)
    kid = 'session_old'
    mgr._sessions['old'] = {'sid': 'old', 'cwd': '/x', 'mode': 'auto',
                            'title': '', 'model': '', 'kimiSessionId': kid,
                            'createdAt': 1, 'lastActive': 1, 'running': False,
                            'dead': True, 'exitCode': None, 'seq': 0,
                            'archived': True, 'worker': {'port': 1}}
    spawned = {}
    monkeypatch.setattr(mgr.pool, 'workerAlive', lambda sid: None)
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: spawned.update(sid=sid, spec=spec)
                        or SimpleNamespace(pid=9))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (True, {
                            'kimiSessionId': kid, 'attachSeq': 0,
                            'replayCount': 0}))
    monkeypatch.setattr(mgr.pool, 'readPort', lambda sid: {'port': 2})
    mgr.create('/x', 'auto', '', kid, '', kimi_session_id=kid, fork=True)
    assert spawned['spec']['kimiSessionId'] == kid
    assert spawned['spec']['fork'] is False


def test_ensure_live_payload_preserves_context_and_no_fork(monkeypatch):
    """_ensureLive 重建节点会话：expects/title/model/effort/mcpServers 保真，
    sessionId 为当前会话且显式 fork=False（load 语义，不产生新副本）。"""
    from modules import agent_nodes as nodesMod
    client = nodesMod.RemoteAcpClient(
        cwd='/mnt/x', mode='auto', node='n', model='m1', effort='high',
        expects='impl', title='实施任务', kimi_session_id='k-orig', fork=True)
    client.node_sid = 'n1'
    client.session_id = 'k-cur'
    servers = [{'type': 'http', 'name': 'deskport',
                'url': 'http://h/api/mcp'}]
    client.mcp_servers = servers
    sent = {}

    def fakeRequest(node, method, path, payload=None, timeout=30):
        sent.update(method=method, path=path, payload=payload)
        return 200, {'sid': 'n2', 'kimiSessionId': 'k-cur', 'attachSeq': 4}

    monkeypatch.setattr(nodesMod, 'nodeRequest', fakeRequest)
    monkeypatch.setattr(nodesMod, 'findNode',
                        lambda name: {'name': name, 'url': 'http://x'})
    client._ensureLive()
    assert sent['method'] == 'POST' and sent['path'] == '/api/sessions'
    p = sent['payload']
    assert p['cwd'] == '/mnt/x' and p['mode'] == 'auto'
    assert p['sessionId'] == 'k-cur'
    assert p['model'] == 'm1' and p['effort'] == 'high'
    assert p['expects'] == 'impl' and p['title'] == '实施任务'
    assert p['mcpServers'] == servers
    assert p['fork'] is False
    assert client.node_sid == 'n2' and client.session_id == 'k-cur'
    assert client.attachSeq == 4


def test_prompt_410_after_reattach_raises_with_clear_error(monkeypatch):
    """重试仍 410（本轮已自动接续过）：抛明确错误，不无限循环。"""
    from modules import agent_nodes as nodesMod
    client = nodesMod.RemoteAcpClient(cwd='/tmp', node='n', prompt_timeout=5)
    client.node_sid = 's1'
    client.session_id = 'k1'
    client._turnEvent = __import__('threading').Event()
    calls = []

    def fakeRequest(node, method, path, payload=None, timeout=30):
        calls.append((method, path))
        if method == 'POST' and path == '/api/sessions':
            return 200, {'sid': 's2', 'kimiSessionId': 'k1'}
        if path.endswith('/prompt'):
            return 410, {'error': '进程已回收'}
        return 200, {}

    monkeypatch.setattr(nodesMod, 'nodeRequest', fakeRequest)
    monkeypatch.setattr(nodesMod, 'findNode',
                        lambda name: {'name': name, 'url': 'http://x'})
    try:
        client.prompt('继续', timeout=5)
        raise AssertionError('应抛错')
    except RuntimeError as e:
        assert '410' in str(e) and '自动接续后仍不可用' in str(e)
    creates = [c for c in calls if c == ('POST', '/api/sessions')]
    prompts = [c for c in calls if c[1].endswith('/prompt')]
    assert len(creates) == 1, '一轮最多自动接续一次'
    assert len(prompts) == 2, '首发 410 → 接续后重试一次'


def test_remote_acp_ignores_stale_permission_404(monkeypatch):
    from modules import agent_nodes
    client = object.__new__(agent_nodes.RemoteAcpClient)
    client.node_sid = 'node-sid'
    client.session_id = 'kimi-sid'
    client.stderr_lines = []
    client.on_permission = lambda params, requestId: 'opt-allow'
    client._node = lambda: {'url': 'http://node'}
    monkeypatch.setattr(agent_nodes, 'nodeRequest',
                        lambda *a, **k: (404, {'ok': False}))
    client._handleEvent({'type': 'permission_request', 'requestId': '1',
                         'title': 'Bash', 'callId': 'c1', 'args': '{}',
                         'options': [], 'paths': []})
    assert client.stderr_lines == []


@pytest.mark.parametrize('code', [404, 409])
def test_remote_acp_stream_stops_on_missing_or_archived(monkeypatch, code):
    import urllib.error
    from modules import agent_nodes
    client = object.__new__(agent_nodes.RemoteAcpClient)
    client._closed = False
    client.attachSeq = 0
    client.node_sid = 'node-sid'
    client._node = lambda: {'url': 'http://node'}

    def gone(*args, **kwargs):
        raise urllib.error.HTTPError('http://node', code, 'gone', {}, None)

    client._openStream = gone
    monkeypatch.setattr(agent_nodes.time, 'sleep',
                        lambda *_: pytest.fail('终止状态不应继续重连'))
    client._streamLoop()


def test_remote_acp_resume_payload_forces_fork_false(monkeypatch):
    """已带当前 sessionId 的续接显式传 fork=False（load）；首次接手才按自报 fork。

    否则 hub 同时传 fork 副本与原会话 + fork=True，节点会二次 fork
    （反馈 3e620007 根因 2）。kimiSessionId 仍随载荷保留供对端/回填对齐。
    """
    from modules import agent_nodes
    payloads = []
    client = agent_nodes.RemoteAcpClient(cwd='/x', node='n',
                                         kimi_session_id='orig', fork=True)

    def fakeRequest(node, method, path, payload, timeout):
        payloads.append(payload)
        return 200, {'sid': 'node-sid', 'kimiSessionId': 'cur',
                     'attachSeq': 0, 'replayCount': 0}
    monkeypatch.setattr(agent_nodes, 'findNode', lambda name: {'url': 'http://n'})
    monkeypatch.setattr(agent_nodes, 'nodeRequest', fakeRequest)
    monkeypatch.setattr(client, '_streamLoop', lambda: None)
    client.start(session_id='cur')
    assert payloads[-1]['sessionId'] == 'cur'
    assert payloads[-1]['kimiSessionId'] == 'orig'
    assert payloads[-1]['fork'] is False
    client.start(session_id=None)
    assert payloads[-1]['kimiSessionId'] == 'orig'
    assert payloads[-1]['fork'] is True


def test_front_load_timeout_on_fork_path_does_not_suggest_fork_again(
        tmp_path, monkeypatch, capsys):
    """已在 fork 路径：‘会话加载超时’不得再提示改用 fork，且输出残留副本 id。"""
    mgr = _registry(tmp_path)
    source, forked = 'session_' + 'a' * 32, 'session_' + 'b' * 32
    spawned = {}
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: spawned.update(sid=sid, spec=spec)
                        or SimpleNamespace(pid=1))
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (False, {
                            'kind': 'load-timeout',
                            'error': 'ACP 请求超时: session/load',
                            'forkedSessionId': forked}))
    monkeypatch.setattr(mgr.pool, 'killWorker', lambda sid: None)
    with pytest.raises(RuntimeError) as e:
        mgr.create('/x', 'auto', '', None, '', kimi_session_id=source,
                   fork=True)
    msg = str(e.value)
    assert spawned['spec']['fork'] is True
    assert spawned['spec']['kimiSessionId'] == source
    assert '会话加载超时（90s）' in msg and forked in msg
    assert '请改用 fork' not in msg and '可改用 fork' not in msg
    assert mgr.pool.reuseResidualFork(source) == forked
    out = capsys.readouterr().out
    assert 'WARN' in out and forked in out


def test_front_failure_reuses_residual_fork_without_stacking(tmp_path, monkeypatch):
    """失败重试复用已 fork 副本（不叠加副本）；成功后清残留，不碰原会话。"""
    mgr = _registry(tmp_path)
    source, forked = 'session_' + 'c' * 32, 'session_' + 'd' * 32
    specs = []
    state = {'fail': True}
    monkeypatch.setattr(mgr.pool, 'spawnWorker',
                        lambda sid, spec: specs.append(spec)
                        or SimpleNamespace(pid=1))
    monkeypatch.setattr(
        mgr.pool, 'waitWorkerReady',
        lambda sid, budget=None: (False, {
            'kind': 'load-timeout',
            'error': 'ACP 请求超时: session/load',
            'forkedSessionId': forked}) if state['fail'] else (
            True, {'kimiSessionId': forked, 'attachSeq': 0,
                   'replayCount': 0}))
    monkeypatch.setattr(mgr.pool, 'killWorker', lambda sid: None)
    monkeypatch.setattr(mgr.pool, 'readPort', lambda sid: {'port': 2})
    with pytest.raises(RuntimeError):
        mgr.create('/x', 'auto', '', None, '', kimi_session_id=source, fork=True)
    assert specs[0]['fork'] is True and specs[0]['kimiSessionId'] == source
    assert mgr.pool.reuseResidualFork(source) == forked
    state['fail'] = False
    h = mgr.create('/x', 'auto', '', None, '', kimi_session_id=source, fork=True)
    assert specs[1]['kimiSessionId'] == forked and specs[1]['fork'] is False
    assert mgr.pool.reuseResidualFork(source) == ''
    assert h.kimi_session_id == forked
    assert source != forked


def test_front_timeout_messages_distinguish_load_timeout_and_in_use(
        tmp_path, monkeypatch):
    """加载超时与占用报错可区分；fork 路径不提示再 fork，fork=false 可提示。"""
    def run(payload, kid='', fork=True):
        mgr = _registry(tmp_path)
        monkeypatch.setattr(mgr.pool, 'spawnWorker',
                            lambda sid, spec: SimpleNamespace(pid=1))
        monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                            lambda sid, budget=None: (False, payload))
        monkeypatch.setattr(mgr.pool, 'killWorker', lambda sid: None)
        with pytest.raises(RuntimeError) as e:
            mgr.create('/x', 'auto', '', None, '', kimi_session_id=kid, fork=fork)
        return str(e.value)
    timeout = run({'kind': 'load-timeout', 'error': 'ACP 请求超时: session/load'})
    busy = run({'kind': 'in-use',
                'error': 'This session is in use by another Kimi Code CLI instance'})
    assert '会话加载超时（90s）' in timeout and '占用' in timeout
    assert '会话被占用（in use）' in busy and '会话加载超时' not in busy
    fork_msg = run({'kind': 'load-timeout',
                    'error': 'ACP 请求超时: session/load'},
                   kid='session_' + 'e' * 32, fork=True)
    assert '可改用 fork' not in fork_msg and '请改用 fork' not in fork_msg
    plain_msg = run({'kind': 'load-timeout',
                     'error': 'ACP 请求超时: session/load'},
                    kid='session_' + 'f' * 32, fork=False)
    assert '可改用 fork 接手' in plain_msg


def test_worker_adopt_records_fork_artifact_and_classifies_timeout(
        tmp_path, monkeypatch):
    """worker fork 成功后写残留产物；load 超时归类 load-timeout，不丢副本 id。"""
    import json

    import worker_main
    forked = 'session_' + '9' * 32
    monkeypatch.setattr(worker_main, 'kimiSessionWorkDir', lambda b, sid: '')
    monkeypatch.setattr(worker_main, 'forkKimiSession',
                        lambda b, sid, cwd=None: forked)

    class S:
        cwd = '/x'
        stderr_lines = []

        def start(self, resume_id=None, mcp_servers=None):
            raise RuntimeError('ACP 请求超时: session/load')

    st = worker_main._State()
    worker_main._adopt(S(), {'kimiSessionId': 'session_' + '1' * 32,
                             'fork': True}, 'kimi', st,
                       str(tmp_path / 'data'), 'w1')
    assert st.failed and st.kind == 'load-timeout'
    assert st.forkedSessionId == forked
    with open(tmp_path / 'data' / 'workers' / 'w1.fork.json',
              encoding='utf-8') as f:
        art = json.load(f)
    assert art == {'source': 'session_' + '1' * 32, 'forkedSessionId': forked}

    class Busy(S):
        def start(self, resume_id=None, mcp_servers=None):
            raise RuntimeError('This session is in use by another Kimi CLI')

    st2 = worker_main._State()
    worker_main._adopt(Busy(), {'kimiSessionId': 'session_' + '2' * 32,
                                'fork': False}, 'kimi', st2)
    assert st2.failed and st2.kind == 'in-use'


def test_worker_budget_exceeds_internal_load_and_fork_timeouts():
    """外层 worker 就绪预算必须覆盖内部合法 load/fork，留有余量。"""
    import acp_session
    import worker_pool
    assert acp_session.LOAD_TIMEOUT_SEC == 90
    assert worker_pool.CREATE_LOAD_TIMEOUT_SEC > acp_session.LOAD_TIMEOUT_SEC
    assert worker_pool.CREATE_LOAD_TIMEOUT_SEC >= (
        acp_session.LOAD_TIMEOUT_SEC + acp_session.FORK_TIMEOUT_SEC)


def test_front_outer_timeout_reads_fork_artifact_and_records_residual(
        tmp_path, monkeypatch):
    """外层超时杀 worker 时仍从 fork 产物登记残留副本，重试不再叠加。"""
    import json
    mgr = _registry(tmp_path)
    source, forked = 'session_' + '7' * 32, 'session_' + '8' * 32
    wdir = tmp_path / 'data' / 'workers'

    def spawn(sid, spec):
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / (sid + '.fork.json')).write_text(
            json.dumps({'source': source, 'forkedSessionId': forked}),
            encoding='utf-8')
        return SimpleNamespace(pid=1)
    monkeypatch.setattr(mgr.pool, 'spawnWorker', spawn)
    monkeypatch.setattr(mgr.pool, 'waitWorkerReady',
                        lambda sid, budget=None: (False, {'kind': 'wait-timeout',
                                                          'error': 'worker 就绪超时'}))
    monkeypatch.setattr(mgr.pool, 'killWorker', lambda sid: None)
    with pytest.raises(RuntimeError) as e:
        mgr.create('/x', 'auto', '', None, '', kimi_session_id=source, fork=True)
    assert 'worker 就绪超时（240s）' in str(e.value)
    assert 'fork 接手' not in str(e.value)
    assert forked in str(e.value)
    assert mgr.pool.reuseResidualFork(source) == forked
