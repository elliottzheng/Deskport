# -*- coding: utf-8 -*-
"""文件归档纯函数回归：流式 ZIP 的 sink 必须满足 zipfile 的写协议。"""
import pathlib
import shutil
import zipfile

from modules import files_archive as archive

BASE = pathlib.Path(__file__).resolve().parent.parent / '.run' / 'pytest_zip'


class CollectSink:
    """同步收集 ZIP 字节，验证 write 返回长度、flush/close 协议。"""

    def __init__(self):
        self.buf = bytearray()
        self.error = None

    def write(self, data):
        self.buf.extend(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass


def test_stream_zip_roundtrip():
    shutil.rmtree(BASE, ignore_errors=True)
    BASE.mkdir(parents=True, exist_ok=True)
    try:
        src = BASE / 'a.txt'
        src.write_text('hello', encoding='utf-8')
        sink = CollectSink()
        archive._buildZip(sink, [str(src)])
        assert sink.error is None
        data = bytes(sink.buf)
        assert data[:2] == b'PK'

        target = BASE / 'out.zip'
        target.write_bytes(data)
        with zipfile.ZipFile(target) as zf:
            assert zf.namelist() == ['a.txt']
            assert zf.read('a.txt') == b'hello'
    finally:
        shutil.rmtree(BASE, ignore_errors=True)

def test_streaming_zip_job(tmp_path):
    src = tmp_path / 'b.txt'
    src.write_text('world', encoding='utf-8')
    job = archive.StreamingZipJob([str(src)])
    job.start()
    data = b''.join(job.chunks())
    job.close()
    assert data[:2] == b'PK'
    target = tmp_path / 'job.zip'
    target.write_bytes(data)
    with zipfile.ZipFile(target) as zf:
        assert zf.read('b.txt') == b'world'


def test_zip_endpoint_accepts_form_encoded(tmp_path):
    """移动端打包下载走隐藏表单 POST（urlencoded）——paths 也要能从表单读。

    旧实现 fetch + r.blob() 整包缓冲，1.3GB 文件夹在手机上先把内存撑爆
    （11-17 主人报「下载文件夹 zip 不起作用」，服务端同时刻 200）。改表单
    提交后浏览器原生流式落盘，本用例守住表单编码这条入口。
    """
    from app import create_app
    app, _sock = create_app(pluginRoots=[], pluginNavDir=str(tmp_path / 'nav'))
    app.config.update(TESTING=True)
    src = tmp_path / 'a.txt'
    src.write_text('hello', encoding='utf-8')
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['authenticated'] = True
        # 表单编码（隐藏表单 POST 的真实形态）
        resp = c.post('/api/files/zip', data={'paths': [str(src)]})
        assert resp.status_code == 200, resp.data[:200]
        assert resp.data[:2] == b'PK'
        assert 'attachment' in resp.headers.get('Content-Disposition', '')
        # JSON 入口照旧（技能包/既有调用方）
        resp2 = c.post('/api/files/zip', json={'paths': [str(src)]})
        assert resp2.status_code == 200 and resp2.data[:2] == b'PK'
        # 空目标仍 404
        assert c.post('/api/files/zip', data={'paths': ['']}).status_code == 404
