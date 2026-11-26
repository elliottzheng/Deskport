# -*- coding: utf-8 -*-
"""反馈 803b1422：CLI 平级协调子命令 registry / message 真跑（桩服务器）。

技能包里的 deskport.py 原先只有 HTTP 端点、没有 CLI 子命令，外部智能体
按 --help 判断"平台没这能力"。这里照外部智能体路径真跑：registry 打印
登记薄行，message 把 to/text 送到 POST /api/agent/message 并回显结果。
"""
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIENT = os.path.join(ROOT, '.agents', 'skills', 'deskport', 'deskport.py')
STUB_TOKEN = 'tok-stub-peer'          # 合成令牌，只进请求头，不落任何对外文件


class _PeerHandler(BaseHTTPRequestHandler):
    sent = []                          # 收到的 POST /api/agent/message 体

    def _json(self, body, status=200):
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path != '/api/agent/registry':
            self._json({'error': 'not found'}, 404)
            return
        self._json({'leads': [{'id': 'ld_abcd1234', 'name': '甲',
                               'kind': 'external', 'status': 'active',
                               'node': 'ai-xmyz'}]})

    def do_POST(self):
        if self.path != '/api/agent/message':
            self._json({'error': 'not found'}, 404)
            return
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0)))
                          or b'{}')
        _PeerHandler.sent.append(body)
        self._json({'seq': 7, 'to': body.get('to')})

    def log_message(self, *a):
        pass


@pytest.fixture
def peerServer():
    _PeerHandler.sent = []
    srv = ThreadingHTTPServer(('127.0.0.1', 0), _PeerHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield 'http://127.0.0.1:%d' % srv.server_address[1]
    srv.shutdown()
    srv.server_close()
    _PeerHandler.sent = []


def _runPeerCli(tmp_path, url, *args):
    d = tmp_path / ('cli-%d' % len(args))
    d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(CLIENT, d / 'deskport.py')
    (d / '.agent-token').write_text(STUB_TOKEN, encoding='utf-8')
    env = {k: v for k, v in os.environ.items() if not k.endswith('_PROXY')}
    for k in ('DESKPORT_TOKEN', 'DESKPORT_URL', 'DESKPORT_NODE', 'DESKPORT_INSECURE'):
        env.pop(k, None)
    p = subprocess.run([sys.executable, 'deskport.py', '--url', url, *args],
                       cwd=str(d), env=env, capture_output=True, encoding='utf-8',
                       errors='replace', timeout=90)
    return p.returncode, p.stdout, p.stderr


def test_cli_registry_prints_rows(peerServer, tmp_path):
    """registry → 一行一个智能体：id 名字 kind 状态 执行点。"""
    code, out, err = _runPeerCli(tmp_path, peerServer, 'registry')
    assert code == 0, err
    assert 'ld_abcd1234' in out and '甲' in out and 'ai-xmyz' in out
    assert '\t' in out and 'Traceback' not in err


def test_cli_message_posts_to_and_text(peerServer, tmp_path):
    """message --to 甲 "..." → 打到 POST /api/agent/message，回显 seq。"""
    code, out, err = _runPeerCli(tmp_path, peerServer, 'message', '--to', '甲', '你好')
    assert code == 0, err
    assert '"seq": 7' in out and 'Traceback' not in err
    assert _PeerHandler.sent == [{'to': '甲', 'text': '你好'}]