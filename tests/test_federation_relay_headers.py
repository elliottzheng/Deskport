# -*- coding: utf-8 -*-
"""联邦转发响应头 — gzip 成员的列表必须完整转发。

成员的 app.gzipText 会把 >1KB 的 JSON 压成 gzip；中枢的 requests 已经把体
透明解压，若把 Content-Encoding / Content-Length（压缩后的长度）一起透传，
WSGI 服务器会按旧长度发解压后的体 —— 浏览器只拿到半截 JSON
（2026-11-17 主人报「文件加载不出来」，4662 字节目录只剩 647）。

这里用只回 gzip 的成员桩断言三件事：中枢要明文（identity）、响应头不带
过期压缩标记、体完整可解析；另有一例模拟不认 identity 的老成员。
"""
import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import pytest

import config
from modules.federation import core as federation
from app import create_app

FED_TOKEN = 'fed-tok-0001'
BIG_ENTRIES = 60


class GzipMember(BaseHTTPRequestHandler):
    TOKEN = 'tok-b'
    LAST = {}
    IGNORE_IDENTITY = False      # True = 无视 Accept-Encoding: identity 照样压

    def _send(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        encoded = self._gzipWanted(body)
        if encoded:
            body = gzip.compress(body, 6)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        if encoded:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _gzipWanted(self, body):
        if len(body) < 1024:
            return False
        if GzipMember.IGNORE_IDENTITY:
            return True
        return 'gzip' in (self.headers.get('Accept-Encoding') or '').lower()

    def do_GET(self):
        GzipMember.LAST = {
            'path': self.path,
            'headers': {k.lower(): v for k, v in self.headers.items()},
        }
        if self.headers.get('X-Deskport-Token') != GzipMember.TOKEN:
            return self._send({'error': 'bad token'}, status=403)
        if self.path.startswith('/api/files'):
            entries = [{'name': 'f%03d.txt' % i, 'path': 'C:\\m\\f%03d.txt' % i,
                        'type': 'file', 'size': i, 'mtime': 1700000000,
                        'hidden': False, 'system': False, 'readonly': False}
                       for i in range(BIG_ENTRIES)]
            return self._send({'currentPath': 'C:\\m', 'parentPath': 'C:\\',
                               'entries': entries})
        return self._send({'error': 'not found'}, status=404)

    def log_message(self, *args):
        pass


@pytest.fixture(scope='module')
def member():
    server = ThreadingHTTPServer(('127.0.0.1', 0), GzipMember)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield 'http://127.0.0.1:%d' % server.server_address[1]
    server.shutdown()


@pytest.fixture(autouse=True)
def cleanState(monkeypatch):
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    federation._cache.clear()
    yield
    GzipMember.IGNORE_IDENTITY = False
    federation._cache.clear()


def remoteEntry(base):
    return {'id': 'b', 'name': 'B机', 'base': base, 'token': 'tok-b',
            'terminal': False, 'apps': [], 'files': True, 'filesWrite': False,
            'models': [], 'model': ''}


def makeHub(monkeypatch, base):
    monkeypatch.setattr(config, 'getRemotes', lambda: [remoteEntry(base)])
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(config, 'getFederationToken', lambda: FED_TOKEN)
    app, _sock = create_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        yield c


def browse(c):
    return c.get('/api/files?path=' + quote('C:\\m', safe='') + '&machine=b')


def test_gzip_listing_relayed_in_full(member, monkeypatch):
    for c in makeHub(monkeypatch, member):
        GzipMember.LAST = {}
        r = browse(c)
        assert r.status_code == 200
        # 中枢要明文: 成员端就不必压缩, 压缩/解压的往返也省掉
        assert GzipMember.LAST['headers'].get('accept-encoding') == 'identity'
        data = r.get_json()
        assert len(data['entries']) == BIG_ENTRIES
        assert [e['name'] for e in data['entries']][:2] == ['f000.txt', 'f001.txt']
        # 压缩标记不得透传; 长度(若有)必须与实体一致
        assert 'Content-Encoding' not in r.headers
        clen = r.headers.get('Content-Length')
        assert clen is None or int(clen) == len(r.data)


def test_member_ignoring_identity_still_relayed_in_full(member, monkeypatch):
    GzipMember.IGNORE_IDENTITY = True
    for c in makeHub(monkeypatch, member):
        r = browse(c)
        assert r.status_code == 200
        assert len(r.get_json()['entries']) == BIG_ENTRIES
        assert 'Content-Encoding' not in r.headers
        clen = r.headers.get('Content-Length')
        assert clen is None or int(clen) == len(r.data)
