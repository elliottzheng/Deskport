# -*- coding: utf-8 -*-
"""联邦上传转发 — 用真 HTTP/Werkzeug 成员桩回归「chunked 撞 multipart」。

2026-11-17 实测：中枢把 request.stream 原样交给 requests，requests 因为没有
长度改用 chunked 发；成员端 Werkzeug 按 chunked 解析，读到 multipart 的
boundary（`----xxxx`）当 chunk 长度 → OSError: Invalid chunk header。
这里用 werkzeug.serving 起真服务器，按生产路径断言。
"""
import io
import threading

import pytest
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

import config
from modules.federation import core as federation
from app import create_app

TOKEN = 'tok-upload'


@pytest.fixture(scope='module')
def member():
    app = Flask('member')
    seen = {}

    @app.post('/api/files/upload')
    def upload():
        seen['te'] = request.headers.get('Transfer-Encoding')
        seen['cl'] = request.headers.get('Content-Length')
        f = request.files.get('file')
        seen['filename'] = f.filename if f else None
        seen['content'] = f.read().decode('utf-8') if f else None
        seen['path'] = request.form.get('path')
        seen['machine'] = request.form.get('machine')
        return jsonify({'ok': True})

    for path, payload in (('/api/files/federation-info',
                           {'maxUploadMB': 8, 'writeRootsConfigured': True}),):
        app.add_url_rule(path, 'info', lambda p=payload: jsonify(p))

    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield 'http://127.0.0.1:%d' % server.server_port, seen
    server.shutdown()


@pytest.fixture()
def hub(member, monkeypatch):
    base = member[0]
    monkeypatch.setattr(config, 'getRemotes', lambda: [
        {'id': 'b', 'name': 'B机', 'base': base, 'token': TOKEN,
         'terminal': False, 'apps': [], 'files': True, 'filesWrite': True,
         'models': [], 'model': ''}])
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    federation._cache.clear()
    app, _sock = create_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        yield c


def test_upload_is_reencoded_not_chunked(hub, member):
    _base, seen = member
    payload = 'x' * 50000                    # 够大：原实现必然走 chunked
    r = hub.post('/api/files/upload?machine=b',
                 data={'path': 'E:\\目标目录', 'execute': 'false',
                       'file': (io.BytesIO(payload.encode('utf-8')), 'demo.txt')},
                 content_type='multipart/form-data')
    assert r.status_code == 200, r.get_data(as_text=True)
    assert seen['te'] is None                # 关键：不能再带 chunked
    assert seen['filename'] == 'demo.txt'
    assert seen['content'] == payload
    assert seen['path'] == 'E:\\目标目录'
    assert seen['machine'] is None           # machine 不该外送（单跳）


def test_upload_forward_keeps_length(hub, member):
    _base, seen = member
    body = b'y' * 12345
    r = hub.post('/api/files/upload?machine=b',
                 data={'path': 'E:\\d', 'file': (io.BytesIO(body), 'a.bin')},
                 content_type='multipart/form-data')
    assert r.status_code == 200
    assert seen['cl'] and int(seen['cl']) > len(body)   # 重算后的整体长度
