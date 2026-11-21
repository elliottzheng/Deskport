# -*- coding: utf-8 -*-
"""html 真预览的服务端契约（A1）— /api/files/download?inline=1 内联原文件。

前端预览 .html/.htm 只做 window.open 同源下载 URL（cookie 自动带上），
浏览器原生渲染；这里钉住端点行为不回退：inline 内联 text/html、缺省仍是
附件下载（非 html 文件的下载语义不变）。
"""
from urllib.parse import quote

import pytest

import config
from app import create_app


@pytest.fixture()
def hub(monkeypatch):
    monkeypatch.setattr(config, 'getRemotes', lambda: [])
    app, _sock = create_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        yield c


def test_html_inline_download_renders_in_browser(tmp_path, hub):
    page = tmp_path / 'demo.html'
    page.write_text('<h1>标题</h1><p>hello</p>', encoding='utf-8')
    r = hub.get('/api/files/download?path=' + quote(str(page), safe='')
                + '&inline=1')
    assert r.status_code == 200
    assert r.headers['Content-Type'].startswith('text/html')
    assert 'attachment' not in (r.headers.get('Content-Disposition') or '')
    assert b'<h1>' in r.data


def test_html_default_download_stays_attachment(tmp_path, hub):
    page = tmp_path / 'demo.html'
    page.write_text('<h1>标题</h1>', encoding='utf-8')
    r = hub.get('/api/files/download?path=' + quote(str(page), safe=''))
    assert r.status_code == 200
    assert 'attachment' in (r.headers.get('Content-Disposition') or '')


def test_non_html_inline_serves_same_bytes(tmp_path, hub):
    blob = (tmp_path / 'data.bin')
    blob.write_bytes(b'\x00\x01binary')
    r = hub.get('/api/files/download?path=' + quote(str(blob), safe='')
                + '&inline=1')
    assert r.status_code == 200
    assert r.data == b'\x00\x01binary'
