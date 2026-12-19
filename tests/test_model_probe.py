# -*- coding: utf-8 -*-
"""R4-10 模型可用性探测：probeOnce 信号语义 / ModelProber 缓存与并发 /
node HTTP 端点 / web 侧呈现与建任务门禁。探测不起真 kimi（dev 实机验收的事），
用假 kimi（.cmd 脚本）锁死「退出码 = 可用性」的契约。"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from agent_node.model_probe import MAX_WORKERS, ModelProber, nowMs, probeOnce

NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        'agent_node')

TOKEN = 'tok-' + 'a' * 24
H = {'X-Agent-Token': TOKEN}


# ---------------------------------------------------------------- 假 kimi

def _makeFakeKimi(tmp_path, mode='exit', code=0, delaySec=0):
    """假 kimi：参数写进 KIMI_PROBE_LOG；mode='branch' 时含 bad → 退出 1。"""
    log = tmp_path / 'kimi-probe.log'
    log.write_text('', encoding='utf-8')
    body = ['@echo off',
            'echo %* >> "%KIMI_PROBE_LOG%"']
    if mode == 'branch':
        body += ['echo %* | findstr /C:"bad" >nul && exit /b 1']
    if delaySec:
        body += ['ping -n %d 127.0.0.1 >nul' % (delaySec + 1)]
    body += ['exit /b %d' % code]
    bin_ = tmp_path / ('fake-kimi-%s.cmd' % mode)
    bin_.write_text('\r\n'.join(body) + '\r\n', encoding='utf-8')
    os.environ['KIMI_PROBE_LOG'] = str(log)
    return str(bin_), str(log)


@pytest.fixture(autouse=True)
def _restoreProbeLogEnv():
    saved = os.environ.pop('KIMI_PROBE_LOG', None)
    yield
    os.environ.pop('KIMI_PROBE_LOG', None)
    if saved is not None:
        os.environ['KIMI_PROBE_LOG'] = saved


# ---------------------------------------------------------------- probeOnce

def test_probe_once_exit_zero_is_usable(tmp_path):
    kimi, log = _makeFakeKimi(tmp_path, mode='exit', code=0)
    usable, error = probeOnce(kimi, 'provider/model-a', str(tmp_path))
    assert usable is True and error == ''
    with open(log, encoding='utf-8') as f:
        assert '-p ok --model provider/model-a' in f.read()


def test_probe_once_nonzero_is_unusable_with_stderr(tmp_path):
    kimi, _log = _makeFakeKimi(tmp_path, mode='branch')
    usable, error = probeOnce(kimi, 'x/bad-alias', str(tmp_path))
    assert usable is False and error != ''


def test_probe_once_timeout_is_unusable(tmp_path):
    kimi, _log = _makeFakeKimi(tmp_path, mode='exit', code=0, delaySec=2)
    usable, error = probeOnce(kimi, 'x/hangs', str(tmp_path), timeout=1)
    assert usable is False and '超时' in error


def test_probe_once_bad_bin_is_unusable(tmp_path):
    assert probeOnce('', 'x/y', str(tmp_path))[0] is False
    usable, error = probeOnce(str(tmp_path / 'no-such.cmd'), 'x/y', str(tmp_path))
    assert usable is False and 'kimi 启动失败' in error


def _waitDrained(prober, timeout=10):
    deadline = time.time() + timeout
    while prober.pending() and time.time() < deadline:
        time.sleep(0.02)


def _stubProber(tmp_path, fn):
    return ModelProber('kimi-unused', str(tmp_path), probe_fn=fn)


def test_prober_flow_usable_unusable_unprobed(tmp_path):
    def fn(kimi, model, cwd, timeout=30):
        return (False, '后端挂了') if 'bad' in model else (True, '')
    prober = _stubProber(tmp_path, fn)
    assert prober.probe(['a/m1', 'b/bad', 'c/m2']) == ['a/m1', 'b/bad', 'c/m2']
    _waitDrained(prober)
    status = prober.status(['a/m1', 'b/bad', 'c/m2', 'd/unprobed'])
    assert status['a/m1']['usable'] is True
    assert status['b/bad']['usable'] is False and '挂了' in status['b/bad']['error']
    assert status['c/m2']['usable'] is True
    # 没探测过的：usable=null、checkedAt=0
    assert status['d/unprobed'] == {'usable': None, 'checkedAt': 0, 'error': ''}
    assert prober.usableModels(['a/m1', 'b/bad', 'c/m2', 'd/unprobed']) \
        == ['a/m1', 'c/m2']
    assert prober.isUsable('a/m1') is True
    assert prober.isUsable('d/unprobed') is None


def test_prober_persists_and_reloads(tmp_path):
    prober = _stubProber(tmp_path, lambda k, m, c, timeout=30: (True, ''))
    prober.probe(['p/m1'])
    _waitDrained(prober)
    revived = _stubProber(tmp_path, lambda k, m, c, timeout=30: (False, '不该再测'))
    assert revived.isUsable('p/m1') is True
    assert revived.probe(['p/m1'], force=False) == []  # 24h 内不重复花钱


def test_prober_ttl_expiry_reports_null(tmp_path):
    stale = {'s/old': {'usable': False, 'checkedAt': nowMs() - 25 * 3600 * 1000,
                       'error': '当时挂了'}}
    (tmp_path / 'model_status.json').write_text(
        json.dumps(stale), encoding='utf-8')
    prober = _stubProber(tmp_path, lambda k, m, c, timeout=30: (True, ''))
    item = prober.status(['s/old'])['s/old']
    assert item['usable'] is None            # 过期 = 当没探测过（放行）
    assert item['checkedAt'] > 0             # 上次探测时间保留可追溯
    assert prober.probe(['s/old'], force=False) == ['s/old']  # 过期后允许自动补测


def test_prober_dedups_inflight_and_force_reruns(tmp_path):
    seen = []
    lock = threading.Lock()

    def fn(kimi, model, cwd, timeout=30):
        with lock:
            seen.append(model)
        time.sleep(0.15)
        return True, ''

    prober = _stubProber(tmp_path, fn)
    assert prober.probe(['d/x']) == ['d/x']
    assert prober.probe(['d/x']) == []       # 排队/在测中的不重复入队
    _waitDrained(prober)
    assert seen == ['d/x']
    assert prober.probe(['d/x'], force=True) == ['d/x']  # 手动触发强制复测
    _waitDrained(prober)
    assert seen == ['d/x', 'd/x']


def test_prober_never_exceeds_two_concurrent(tmp_path):
    state = {'cur': 0, 'peak': 0}
    lock = threading.Lock()

    def fn(kimi, model, cwd, timeout=30):
        with lock:
            state['cur'] += 1
            state['peak'] = max(state['peak'], state['cur'])
        time.sleep(0.1)
        with lock:
            state['cur'] -= 1
        return True, ''

    prober = _stubProber(tmp_path, fn)
    assert MAX_WORKERS == 2
    assert len(prober.probe(['c/%d' % i for i in range(6)])) == 6
    _waitDrained(prober)
    assert state['peak'] <= 2 and state['peak'] >= 1


def test_worker_survives_probe_fn_crash(tmp_path):
    def fn(kimi, model, cwd, timeout=30):
        raise RuntimeError('炸了')
    prober = _stubProber(tmp_path, fn)
    prober.probe(['x/1', 'x/2'])
    _waitDrained(prober)
    for m in ('x/1', 'x/2'):
        assert prober.isUsable(m) is False
        assert '炸了' in prober.status([m])[m]['error']


def test_probe_timeout_config_defaults_and_invalid(monkeypatch):
    import config
    for raw, expected in ((None, 30), (45, 45), ('60', 60), (4, 30),
                          (601, 30), (True, 30), (3.5, 30)):
        monkeypatch.setattr(config, 'load',
                            lambda raw=raw: {'modelProbeTimeoutSec': raw})
        assert config.getModelProbeTimeoutSec() == expected


def test_probe_timeout_config_and_preflight_budget(monkeypatch):
    import config
    from modules import agent_nodes, model_availability as avail
    monkeypatch.setattr(config, 'getModelProbeTimeoutSec', lambda: 75)
    assert avail.modelPreflightTimeoutSec() == 80
    sent = {}

    def request(node, method, path, payload=None, timeout=30):
        sent.update(path=path, payload=payload)
        return 200, {'queued': 1, 'models': ['m'], 'timeoutSec': 75}
    monkeypatch.setattr(agent_nodes, 'findNode', lambda name: {'name': name})
    monkeypatch.setattr(agent_nodes, 'nodeRequest', request)
    status, body = avail.probeNodeModels('n1', ['m'])
    assert status == 200 and sent['payload']['timeout'] == 75
    assert body['timeoutSec'] == 75
    for value in (5, 30, 600, '45'):
        assert config.normalizeModelProbeTimeoutSec(value) == int(value)
    for value in (4, 601, True, 3.5, 'bad'):
        with pytest.raises(ValueError):
            config.normalizeModelProbeTimeoutSec(value)


def test_timeout_reason_expires_quickly_and_automatic_retry(tmp_path, monkeypatch):
    import agent_node.model_probe as probeMod
    clock = {'ms': 1_000_000}
    monkeypatch.setattr(probeMod, 'nowMs', lambda: clock['ms'])
    calls = []

    def fn(kimi, model, cwd, timeout=30):
        calls.append(timeout)
        return (True, '') if len(calls) > 1 else (False, '探测超时(%ds)' % timeout)
    prober = _stubProber(tmp_path, fn)
    assert prober.probe(['slow/m'], timeout=45) == ['slow/m']
    _waitDrained(prober)
    item = prober.status(['slow/m'])['slow/m']
    assert item['usable'] is False and item['reason'] == 'timeout'
    assert item['timeoutSec'] == 45 and item['retryAfterSec'] == 60
    assert prober.probe(['slow/m'], force=False) == []
    clock['ms'] += 61_000
    assert prober.status(['slow/m'])['slow/m']['usable'] is None
    assert prober.probe(['slow/m'], force=False, timeout=5) == ['slow/m']
    _waitDrained(prober)
    assert prober.status(['slow/m'])['slow/m']['usable'] is True


def test_manual_force_probe_bypasses_fresh_timeout_cache(tmp_path):
    calls = []

    def fn(kimi, model, cwd, timeout=30):
        calls.append(timeout)
        return False, '探测超时(%ds)' % timeout
    prober = _stubProber(tmp_path, fn)
    prober.probe(['slow/m'], timeout=30)
    _waitDrained(prober)
    assert prober.probe(['slow/m'], force=True, timeout=5) == ['slow/m']
    _waitDrained(prober)
    assert calls == [30, 5]


def test_model_gate_distinguishes_timeout_from_unavailable(monkeypatch):
    from modules import model_availability as avail
    status = {'m': {'usable': False, 'checkedAt': 1, 'reason': 'timeout',
                    'timeoutSec': 75, 'retryAfterSec': 60,
                    'error': '探测超时(75s)'}}
    monkeypatch.setattr(avail, 'nodeModelStatus',
                        lambda name: {'modelStatus': status, 'usableModels': []})
    err, _ = avail.modelGate('n1', 'm')
    assert '探测超时(75s)' in err and '不可用' not in err
    status['m'].update(reason='unavailable', error='模型不存在', timeoutSec=0)
    err, _ = avail.modelPreflight('n1', 'm')
    assert '不可用' in err and '模型不存在' in err


def test_expired_timeout_is_unknown_to_web_cache(monkeypatch):
    from modules import agent_nodes, model_availability as avail
    cached = {'n1': {'models': ['m'], 'default': 'm', 'modelStatus': {
        'm': {'usable': False, 'checkedAt': 1, 'reason': 'timeout',
              'timeoutSec': 30, 'error': '探测超时(30s)'}}}}
    monkeypatch.setattr(agent_nodes, '_healthModelsCached', lambda maxAgeSec=60: cached)
    monkeypatch.setattr(agent_nodes, 'nodeModelsFor', lambda name, entry=None: (['m'], 'm'))
    assert avail.nodeModelStatus('n1')['modelStatus'] == {}
    assert avail.modelGate('n1', 'm')[0] is None


def _freePort():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(port, path, payload=None, token=TOKEN):
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8') \
        if payload is not None else None
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path),
                                 data=data, method='POST' if data else 'GET')
    req.add_header('X-Agent-Token', token)
    req.add_header('Content-Type', 'application/json')
    try:
        with _opener.open(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode('utf-8', 'replace') or '{}')


def _waitForHealth(port, cond, timeout=10):
    """轮询 /health 直到 cond 成立；返回最后一份 health。"""
    deadline, health = time.time() + timeout, {}
    while time.time() < deadline:
        try:
            health = _http(port, '/health')[1]
            if cond(health):
                break
        except Exception:
            pass
        time.sleep(0.2)
    return health


def test_node_health_and_probe_endpoint(tmp_path):
    tokenFile = tmp_path / 'node.token'
    tokenFile.write_text(TOKEN, encoding='utf-8')
    kimi, _log = _makeFakeKimi(tmp_path, mode='branch')
    # USERPROFILE 指到空目录：声明清单为空，启动默认扫描无事可做，
    # 测试不碰真实 ~/.kimi-code/config.toml
    home = tmp_path / 'home'
    home.mkdir()
    env = dict(os.environ)
    env['USERPROFILE'] = str(home)
    data = tmp_path / 'data'
    port = _freePort()
    proc = subprocess.Popen(
        [sys.executable, 'agent_node.py', '--port', str(port),
         '--token-file', str(tokenFile), '--kimi', kimi, '--data', str(data)],
        cwd=NODE_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        _waitForHealth(port, lambda h: h.get('ok') is True)
        # 未探测：usableModels 空
        status, health = _http(port, '/health')
        assert status == 200 and health['modelStatus'] == {}
        assert health['usableModels'] == []
        # 未认证 401；坏参数 400
        assert _http(port, '/api/probe-models', {'models': ['x']}, token='')[0] == 401
        assert _http(port, '/api/probe-models', {'models': 'x'})[0] == 400
        # 手动触发：bad 别名退出 1 → false；其余 true
        status, probed = _http(port, '/api/probe-models',
                               {'models': ['m-ok', 'm-bad']})
        assert status == 200 and probed == {'queued': 2,
                                            'models': ['m-ok', 'm-bad'],
                                            'timeoutSec': 30}
        health = _waitForHealth(port, lambda h: (
            (h.get('modelStatus') or {}).get('m-ok', {}).get('usable')
            is not None and (h.get('modelStatus') or {}).get('m-bad', {})
            .get('usable') is not None))
        ms = health['modelStatus']
        assert ms['m-ok']['usable'] is True and ms['m-ok']['reason'] == 'ok'
        assert ms['m-bad']['usable'] is False and ms['m-bad']['error']
        assert ms['m-bad']['reason'] == 'unavailable'
        assert health['usableModels'] == ['m-ok']
        status, probed = _http(port, '/api/probe-models',
                               {'models': ['m-extra'], 'timeout': 45})
        assert status == 200 and probed['timeoutSec'] == 45
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
