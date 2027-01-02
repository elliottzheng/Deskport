# -*- coding: utf-8 -*-
"""CodexSession 契约测试：fake codex app-server，验事件映射与审批流。"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'agent_node'))
from codex_session import CodexSession  # noqa: E402

FAKE = r'''
import sys, json
if '--version' in sys.argv:
    print('codex-cli 0.180.0'); sys.exit(0)
for line in sys.stdin:
    m = json.loads(line); meth = m.get('method')
    if meth == 'initialize':
        print(json.dumps({"id": m['id'], "result": {"userAgent": "x/0.180.0 (mock)"}}), flush=True)
    elif meth == 'thread/start':
        print(json.dumps({"id": m['id'], "result": {"thread": {"id": "th-1"}, "model": "gpt-6.2-sol"}}), flush=True)
    elif meth == 'turn/start':
        print(json.dumps({"id": m['id'], "result": {"turn": {"id": "tu-1"}}}), flush=True)
        print(json.dumps({"id": 7, "method": "item/commandExecution/requestApproval",
                          "params": {"command": "echo hi", "itemId": "i1"}}), flush=True)
    elif m.get('id') == 7:
        assert m['result']['decision'] == 'accept'
        print(json.dumps({"method": "item/agentMessage/delta",
                          "params": {"delta": "ok"}}), flush=True)
        print(json.dumps({"method": "turn/completed",
                          "params": {"turn": {"id": "tu-1", "status": "completed"}}}), flush=True)
'''


def test_codex_session_turn_and_approval(tmp_path):
    fake = tmp_path / 'fake_codex.py'
    fake.write_text(FAKE, encoding='utf-8')
    s = CodexSession('t1', str(tmp_path), 'manual',
                     '%s %s' % (sys.executable, fake), 't', 'gpt-6.2-sol', 'medium')
    # codex_bin 带空格时按单路径处理会失败；测试用包装脚本
    wrapper = tmp_path / ('fake_codex.bat' if os.name == 'nt' else 'fake_codex.sh')
    if os.name == 'nt':
        wrapper.write_text('@echo off\r\n"%s" "%s" %%*\r\n' % (sys.executable, fake))
    else:
        wrapper.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, fake))
        wrapper.chmod(0o755)
    s.codex_bin = str(wrapper)
    home = tmp_path / 'codex-home'; home.mkdir()
    (home / 'auth.json').write_text('{}')
    os.environ['CODEX_WORKER_HOME'] = str(home)
    assert s.start() == 'th-1'
    ev, box = s.enqueuePrompt('hi')
    for _ in range(50):
        if s.submitDecision('7', 'approved'):
            break
        time.sleep(0.1)
    assert ev.wait(10)
    assert box['result']['stopReason'] == 'end_turn'
    types = [e['type'] for e in s.ring.since(0)]
    assert types == ['ready', 'permission_request', 'permission_result',
                     'update', 'turn_end']
    assert s.meta()['engine'] == 'codex'
    s.stop()
