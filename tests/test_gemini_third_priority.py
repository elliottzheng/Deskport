# -*- coding: utf-8 -*-
"""Gemini 二次复审第三优先级回归: P2-2 challenge 按 IP 限速+LRU /
_seen_nonces 上限、P2-1 FederationTransport 统一 call、CLI 补齐
(exec --timeout/task-*/sftp-*/--deny 通用化/JSON 友好报错)、双 CLI
收敛指向。真实 WS 环回在 test_federation_ws_loopback.py。"""
import importlib.util
import io
import json
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), '..')


def _load_cli():
    spec = importlib.util.spec_from_file_location(
        'deskport_cli', os.path.join(ROOT, 'sdk', 'deskport_cli.py'))
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


cli = _load_cli()


def run_cli(monkeypatch, tmp_path, argv, payload=None):
    cfg = {'default': 'hub', 'profiles': {
        'hub': {'url': 'http://hub:6789', 'token': 'tok', 'node': 'local'}}}
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(cfg), encoding='utf-8')
    monkeypatch.setattr(cli, 'CONFIG', str(path))
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=30):
        calls.append({'method': req.get_method(), 'url': req.full_url,
                      'timeout': timeout,
                      'body': json.loads(req.data) if req.data else None})
        return Resp(json.dumps(payload or {'ok': True}).encode())

    monkeypatch.setattr(cli.urllib.request, 'urlopen', fake)
    try:
        cli.main(argv)
    except SystemExit as e:
        if e.code not in (0, None):
            raise
    return calls


# ---------------------------------------------------------------- P2-2
def test_challenge_per_ip_outstanding_and_rate():
    from modules.federation.challenge import ChallengePool
    pool = ChallengePool(per_ip_outstanding=2, per_ip_rate=3)
    a1, a2 = pool.issue('1.1.1.1'), pool.issue('1.1.1.1')
    assert a1 and a2
    assert pool.issue('1.1.1.1') == ''          # 未用数超限只拒该 IP
    assert pool.issue('2.2.2.2')                # 他人不受影响
    assert pool.take(a1) and not pool.take(a1)  # 一次性
    assert pool.issue('1.1.1.1')                # 消费后可再签
    assert pool.issue('1.1.1.1') == ''          # 窗口速率超限


def test_challenge_global_lru_evicts_oldest_not_reject_all():
    from modules.federation.challenge import ChallengePool
    pool = ChallengePool(global_cap=3, per_ip_outstanding=99,
                         per_ip_rate=99)
    issued = [pool.issue('10.0.0.%d' % i) for i in range(5)]
    assert all(issued) and len(pool) == 3
    assert not pool.take(issued[0])             # 最旧被 LRU 淘汰
    assert pool.take(issued[-1])                # 最新仍有效


def test_hub_issue_challenge_passes_ip():
    from modules.federation.ws_hub import HubRegistry
    from modules.federation.queue import OfflineQueue
    import tempfile
    reg = HubRegistry(lambda mid: None, queue=OfflineQueue(
        os.path.join(tempfile.mkdtemp(), 'q.json')))
    for _ in range(5):
        assert reg.issue_challenge('9.9.9.9')
    assert reg.issue_challenge('9.9.9.9') == ''
    assert reg.issue_challenge('8.8.8.8')


def test_seen_nonces_capped(monkeypatch):
    from modules.federation import client as federation_client, ws as federation_ws
    from modules.federation.client import FederationClient
    monkeypatch.setattr(federation_client, 'SEEN_NONCE_CAP', 5)
    from modules.federation import crypto as fc
    client = FederationClient(
        'http://hub', 'm1', 'M1', report_provider=lambda scope: {},
        pinned_public=fc.b64u(federation_ws.hub_public()))
    for i in range(12):
        frame = federation_ws.sign_frame(
            {'type': 'pong', 'payload': {}, 'actor': 'hub-owner'})
        client.handle_frame(frame)
    assert len(client._seen_nonces) == 5


# ---------------------------------------------------------------- P2-1
def test_transport_pull_and_ws_unified_call():
    from modules.federation import transport as ft

    def http(member, method, path, payload, timeout):
        return 200, {'via': 'http', 'path': path}

    pull = {'id': 'p1', 'transport': 'pull', 'base': 'http://x'}
    assert ft.member_call(pull, 'GET', '/api/tasks', http_call=http) \
        == (200, {'via': 'http', 'path': '/api/tasks'})
    assert ft.transport_for(pull).frame_call(pull, 'exec.run', {}, 'a') \
        ['code'] == 502

    class FakeRegistry:
        def call(self, mid, ftype, payload, actor, capability=None,
                 need='read', timeout=30):
            assert ftype == 'task.create' and capability == 'tasks'
            assert payload['requestedTaskId']
            return {'status': 201, 'task': {'id': payload['requestedTaskId']}}

    ws = {'id': 'w1', 'transport': 'ws'}
    code, body = ft.member_call(ws, 'POST', '/api/tasks', {},
                                registry=FakeRegistry())
    assert code == 201 and body['task']['id']
    # 终审非阻断: 全仓判传输种类只走 transport_name/is_ws
    assert ft.is_ws(ws) and not ft.is_ws(pull)
    assert ft.is_ws('ws') and not ft.is_ws('pull') and not ft.is_ws(None)
    assert ft.transport_name({}) == 'pull'
    assert ft.transport_name({'transport': 'bogus'}) == 'pull'


def test_member_call_entrypoints_route_through_transport(monkeypatch):
    from modules.federation import node_health as federation_node_health, transport as federation_transport
    seen = []
    monkeypatch.setattr(federation_transport, 'member_call',
                        lambda *a, **k: seen.append(a) or (200, {}))
    member = {'id': 'p1', 'transport': 'pull', 'base': 'http://x'}
    assert federation_node_health.memberCall(member, 'GET', '/x') \
        == (200, {})
    assert seen and seen[0][1] == 'GET'


# ---------------------------------------------------------------- CLI
def test_exec_timeout_flag(monkeypatch, tmp_path):
    calls = run_cli(monkeypatch, tmp_path,
                    ['exec', '--timeout', '42', '--', 'echo', 'hi'],
                    payload={'out': '', 'err': '', 'exit': 0})
    assert calls[0]['body']['timeoutSec'] == 42
    assert calls[0]['timeout'] == 102
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, tmp_path,
                ['exec', '--timeout', '0', '--', 'echo'])


def test_task_and_sftp_subcommands(monkeypatch, tmp_path):
    cases = [
        (['task-cancel', 't1'], '/api/tasks/t1/cancel', {}),
        (['task-answer', 't1', 'r1', 'yes'], '/api/tasks/t1/answer',
         {'requestId': 'r1', 'text': 'yes'}),
        (['task-result', 't1', '{"ok":true}'], '/api/tasks/t1/result',
         {'ok': True}),
        (['sftp-delete', '/tmp/a'], '/api/agent/sftp/delete',
         {'node': 'local', 'path': '/tmp/a'}),
        (['sftp-delete', '--recursive', '/tmp/a'],
         '/api/agent/sftp/delete',
         {'node': 'local', 'path': '/tmp/a', 'recursive': True}),
        (['sftp-mkdir', '/tmp/d'], '/api/agent/sftp/mkdir',
         {'node': 'local', 'path': '/tmp/d'}),
        (['sftp-rename', '/tmp/a', '/tmp/b'], '/api/agent/sftp/rename',
         {'node': 'local', 'from': '/tmp/a', 'to': '/tmp/b'}),
    ]
    for argv, path, body in cases:
        calls = run_cli(monkeypatch, tmp_path, argv)
        assert calls[0]['url'].endswith(path), argv
        assert calls[0]['body'] == body, argv


def test_deny_default_generic_no_private_literals():
    assert '13214' not in cli.DEFAULT_DENY
    assert 'promote' not in cli.DEFAULT_DENY
    src = open(os.path.join(ROOT, 'sdk', 'deskport_cli.py'),
               encoding='utf-8').read()
    assert '13214' not in src and 'promote.sh' not in src


def test_json_parse_friendly_no_traceback(monkeypatch, tmp_path, capsys):
    for argv in (['call', 'POST', '/api/x', '{bad'],
                 ['wi-new', '{bad'],
                 ['task-result', 't1', '{bad']):
        with pytest.raises(SystemExit) as e:
            run_cli(monkeypatch, tmp_path, argv)
        # envelope 整改后：人话错误打 stderr、退出码 1（--json 时进 envelope）
        assert e.value.code == 1
        assert '不是合法 JSON' in capsys.readouterr().err


def test_dual_cli_convergence_pointer():
    skill = open(os.path.join(ROOT, '.agents', 'skills', 'deskport',
                              'deskport.py'), encoding='utf-8').read()
    assert 'CLI 正本是仓库 sdk/deskport_cli.py' in skill
    assert '不再新增子命令' in skill


def test_check_frontend_utf8_stdio_and_ci_env(monkeypatch):
    """三次复审: check_frontend 在 Windows GBK/cp1252 下打印 ℹ 必崩,
    入口须 reconfigure utf-8, CI 须设 PYTHONUTF8 并含核心 19 文件。"""
    spec = importlib.util.spec_from_file_location(
        'check_frontend', os.path.join(ROOT, 'tools', 'check_frontend.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen = []

    class FakeStream:
        def reconfigure(self, **kw):
            seen.append(kw)

    monkeypatch.setattr(mod.sys, 'stdout', FakeStream())
    monkeypatch.setattr(mod.sys, 'stderr', FakeStream())
    mod._utf8_stdio()
    assert seen == [{'encoding': 'utf-8', 'errors': 'replace'}] * 2
    with open(os.path.join(ROOT, '.github', 'workflows', 'ci.yml'),
              encoding='utf-8') as fh:
        ci = fh.read()
    assert "PYTHONUTF8: '1'" in ci
    for name in ('test_fed_update.py', 'test_fed_update_push.py',
                 'test_gemini_p0_34.py', 'test_gemini_security_tail.py',
                 'test_gemini_rereview2.py',
                 'test_gemini_second_priority_ops.py',
                 'test_agent_docs_coverage.py'):
        assert 'tests/' + name in ci, name


def test_registry_import_path_unified():
    """三次复审+终审: registry 统一从 federation.ws_hub 取, 不走
    federation.ws.__getattr__ 转发 (monkeypatch 会污染 __dict__)。
    AST 递归扫 modules/**/*.py (含 federation 子包): 禁从 ws 导入
    registry、禁 ws.registry 属性访问 (别名导入同样抓)。"""
    import ast
    import glob
    ws_aliases = {'ws'}          # from modules.federation import ws [as x]
    offenders = []
    for path in glob.glob(os.path.join(ROOT, 'modules', '**', '*.py'),
                          recursive=True):
        with open(path, encoding='utf-8') as fh:
            tree = ast.parse(fh.read(), path)
        aliases = set(ws_aliases)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ''
                names = {a.name for a in node.names}
                if mod in ('modules.federation.ws', 'federation.ws') \
                        and 'registry' in names:
                    offenders.append((path, node.lineno, 'from ws import registry'))
                if mod == 'modules.federation':
                    for a in node.names:
                        if a.name == 'ws':
                            aliases.add(a.asname or 'ws')
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name == 'modules.federation.ws' and a.asname:
                        aliases.add(a.asname)
            elif isinstance(node, ast.Attribute) and node.attr == 'registry' \
                    and isinstance(node.value, ast.Name) \
                    and node.value.id in aliases:
                offenders.append((path, node.lineno, 'ws.registry'))
    assert not offenders, offenders
