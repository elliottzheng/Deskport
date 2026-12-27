# -*- coding: utf-8 -*-
"""复合节点 exec 经 WS: Hub 路径映射 + 成员子节点 dispatch。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_member_exec_unknown_node_404():
    from modules.federation.member import _exec_run
    r = _exec_run({'command': 'echo hi', 'node': 'no-such-node-xyz'}, 't')
    assert r['code'] == 404


def test_member_exec_local_still_works():
    from modules.federation.member import _exec_run
    r = _exec_run({'command': 'echo ws-local-ok', 'node': 'local'}, 't')
    assert r['exit'] == 0 and 'ws-local-ok' in r['out']


def test_hub_relay_ws_composite_path(monkeypatch):
    import app as appmod
    from modules import agent_federation
    seen = {}

    class FakeTransport:
        def frame_call(self, member, ftype, payload, actor, **kw):
            seen.update(ftype=ftype, payload=payload, kw=kw)
            return {'exit': 0, 'out': 'ok', 'status': 200}

    import modules.federation.transport as transport
    monkeypatch.setattr(transport, 'WsTransport', FakeTransport)
    with appmod.app.test_request_context():
        resp, code = agent_federation._relayWs(
            {'name': 'Dot-2'}, 'agent.exec', {'name': 'XMU', 'transport': 'ws'},
            '/api/agent/nodes/codexmu/exec', {'command': 'hostname'},
            node='XMU/codexmu')
    assert code == 200
    assert seen['ftype'] == 'exec.run'
    assert seen['payload']['node'] == 'codexmu'
    assert seen['kw']['capability'] == 'exec'
