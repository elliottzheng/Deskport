# -*- coding: utf-8 -*-
"""文件夹「发送到…」回归 — 递归收集 / 目标端建目录 / 失败清单 / 上限拦截。

风格同 tests/test_files_relay_direct.py：双桩真实 HTTP 链路。源桩伺服
目录列表 + 下载（Windows 风格路径），目标桩伺服 new-folder / upload /
自己的 relay（直连语义）。hub 端 POST /api/files/relay 拿任务号，轮询
GET /api/files/relay-job 到终态再断言目标端看到的东西。
"""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import config
from modules.federation import core as federation
from app import create_app

FED_TOKEN = 'fed-tok-0002'

# 源成员的内存树（C:\\src，Windows 风格路径走 _remoteJoin 的反斜杠分支）
SRC_FILES = {
    'C:\\src\\a.txt': b'alpha',
    'C:\\src\\sub\\b.txt': b'beta-01',
    'C:\\src\\sub\\deep\\c.txt': b'gamma',
}
SRC_EMPTY_DIRS = ['C:\\src\\empty']
SRC_MISSING = set()          # 列表里有、下载 404 的文件（失败清单用例）


def _entry(name, path, etype, size=0):
    return {'name': name, 'path': path, 'type': etype, 'size': size,
            'mtime': 1700000000, 'hidden': False, 'system': False,
            'readonly': False}


def _listing(dirPath):
    prefix = dirPath.rstrip('\\') + '\\'
    entries, seen = [], set()
    for path, content in SRC_FILES.items():
        if not path.startswith(prefix):
            continue
        rest = path[len(prefix):]
        if '\\' in rest:
            sub = rest.split('\\', 1)[0]
            if sub not in seen:
                seen.add(sub)
                entries.append(_entry(sub, prefix + sub, 'folder'))
        else:
            entries.append(_entry(rest, path, 'file', len(content)))
    for extra in SRC_MISSING:
        if extra.startswith(prefix) and '\\' not in extra[len(prefix):]:
            entries.append(_entry(extra[len(prefix):], extra, 'file', 3))
    for d in SRC_EMPTY_DIRS:
        if d.startswith(prefix) and '\\' not in d[len(prefix):]:
            entries.append(_entry(d[len(prefix):], d, 'folder'))
    return entries


class SourceStub(BaseHTTPRequestHandler):
    """源成员桩：目录列表 + 下载，验令牌。"""
    TOKEN = 'tok-src'
    DOWNLOADS = []

    def do_GET(self):
        if self.headers.get('X-Deskport-Token') != SourceStub.TOKEN:
            return self._json({'error': 'bad token'}, 403)
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == '/api/files':
            dirPath = (qs.get('path') or [''])[0]
            if dirPath.rstrip('\\') in ('C:\\src', 'C:\\src\\sub',
                                        'C:\\src\\sub\\deep', 'C:\\src\\empty'):
                return self._json({'currentPath': dirPath, 'parentPath': 'C:\\',
                                   'entries': _listing(dirPath)})
            return self._json({'error': '路径不存在'}, 404)
        if parsed.path == '/api/files/download':
            path = (qs.get('path') or [''])[0]
            SourceStub.DOWNLOADS.append(path)
            if path in SRC_FILES:
                return self._bytes(SRC_FILES[path])
            return self._json({'error': '源文件不存在'}, 404)
        return self._json({'error': 'not found'}, 404)

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, data):
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class DestStub(BaseHTTPRequestHandler):
    """目标成员桩：new-folder / upload / 直连 relay，验令牌。"""
    TOKEN = 'tok-dest'
    VISIBLE = []
    SRC_BASE = ''
    EXISTS = set()            # 已存在的目录（new-folder 回 409）
    MKDIRS = []               # [(parent, name)]
    UPLOADS = []              # [(destDir, filename)]
    FETCHED = {}              # 直连拉到的 {srcPath: bytes}

    def do_GET(self):
        if self.headers.get('X-Deskport-Token') != DestStub.TOKEN:
            return self._json({'error': 'bad token'}, 403)
        if urlparse(self.path).path == '/api/federation/summary':
            return self._json({'visiblePeers': DestStub.VISIBLE})
        return self._json({'error': 'not found'}, 404)

    def do_POST(self):
        if self.headers.get('X-Deskport-Token') != DestStub.TOKEN:
            return self._json({'error': 'bad token'}, 403)
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length else b''
        path = urlparse(self.path).path
        if path == '/api/files/new-folder':
            payload = json.loads(raw or b'{}')
            parent, name = payload.get('path') or '', payload.get('name') or ''
            DestStub.MKDIRS.append((parent, name))
            if (parent, name) in DestStub.EXISTS or \
                    (parent.rstrip('\\') + '\\' + name) in DestStub.EXISTS:
                return self._json({'error': '同名条目已存在'}, 409)
            return self._json({'ok': True, 'path': parent + '\\' + name})
        if path == '/api/files/upload':
            destDir = re.search(rb'name="path"\r\n\r\n([^\r]*)', raw)
            filenames = re.findall(rb'filename="([^"]+)"', raw)
            DestStub.UPLOADS.append(((destDir.group(1).decode('utf-8') if destDir else ''),
                                     filenames[0].decode('utf-8') if filenames else ''))
            return self._json({'ok': True})
        if path == '/api/files/relay':
            # 模拟真实 dest relay（成员→本机直连分支）：自己向源下载
            payload = json.loads(raw or b'{}')
            import requests as _rq
            resp = _rq.get(
                DestStub.SRC_BASE + '/api/files/download?path=' + payload['srcPath'],
                headers={'X-Deskport-Token': SourceStub.TOKEN}, timeout=10)
            if resp.status_code != 200:
                return self._json({'error': '发送失败: 成员下载失败（HTTP %d）'
                                           % resp.status_code}, 502)
            DestStub.FETCHED[payload['srcPath']] = resp.content
            return self._json({'ok': True, 'target': payload['destDir']})
        return self._json({'error': 'not found'}, 404)

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope='module')
def peers():
    s1 = ThreadingHTTPServer(('127.0.0.1', 0), SourceStub)
    s2 = ThreadingHTTPServer(('127.0.0.1', 0), DestStub)
    for srv in (s1, s2):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    DestStub.SRC_BASE = 'http://127.0.0.1:%d' % s1.server_address[1]
    yield ('http://127.0.0.1:%d' % s1.server_address[1],
           'http://127.0.0.1:%d' % s2.server_address[1])
    s1.shutdown()
    s2.shutdown()


def _resetStubs(srcBase):
    SourceStub.DOWNLOADS = []
    DestStub.VISIBLE = []
    DestStub.EXISTS = set()
    DestStub.MKDIRS = []
    DestStub.UPLOADS = []
    DestStub.FETCHED = {}
    DestStub.SRC_BASE = srcBase
    SRC_MISSING.clear()


def _hub(peers, monkeypatch):
    srcBase, destBase = peers
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    monkeypatch.setattr(config, 'getRemotes', lambda: [
        {'id': 'src', 'name': '源机', 'base': srcBase, 'token': SourceStub.TOKEN,
         'terminal': False, 'apps': [], 'files': True, 'filesWrite': False,
         'models': [], 'model': ''},
        {'id': 'dest', 'name': '目标机', 'base': destBase, 'token': DestStub.TOKEN,
         'terminal': False, 'apps': [], 'files': True, 'filesWrite': True,
         'models': [], 'model': ''}])
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(config, 'getFederationToken', lambda: FED_TOKEN)
    app, _ = create_app()
    app.config.update(TESTING=True)
    return app


def _client(app):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['authenticated'] = True
    return client


def _send(client, srcMachine, srcPath, destMachine, destDir):
    return client.post('/api/files/relay', json={
        'srcMachine': srcMachine, 'srcPath': srcPath,
        'destMachine': destMachine, 'destDir': destDir})


def _poll(client, jobId, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get('/api/files/relay-job?id=' + jobId)
        assert r.status_code == 200, r.get_json()
        data = r.get_json()
        if data['state'] != 'running':
            return data
        time.sleep(0.05)
    pytest.fail('relay 任务超时未结束: %s' % jobId)


def _localTree(tmp_path):
    root = tmp_path / 'proj'
    (root / 'sub' / 'deep').mkdir(parents=True)
    (root / 'empty').mkdir()
    (root / 'a.txt').write_bytes(b'alpha')
    (root / 'sub' / 'b.txt').write_bytes(b'beta-01')
    (root / 'sub' / 'deep' / 'c.txt').write_bytes(b'gamma')
    return root


def test_folder_local_to_member_walks_and_builds_tree(peers, monkeypatch, tmp_path):
    """本机 → 成员：递归收集、目标端按相对路径建目录（含空目录）、逐文件上传。"""
    srcBase, _destBase = peers
    _resetStubs(srcBase)
    app = _hub(peers, monkeypatch)
    client = _client(app)
    root = _localTree(tmp_path)
    r = _send(client, 'local', str(root), 'dest', 'D:\\inbox')
    assert r.status_code == 200
    start = r.get_json()
    assert start['job'] and start['state'] == 'running'
    assert start['total'] == 3
    job = _poll(client, start['job'])
    assert job['state'] == 'done'
    assert job['sent'] == 3 and not job['failed']
    assert job['rootName'] == 'proj'
    # 上传落在按相对路径建出的目录里
    destDirs = {d for d, _f in DestStub.UPLOADS}
    assert destDirs == {'D:\\inbox\\proj', 'D:\\inbox\\proj\\sub',
                        'D:\\inbox\\proj\\sub\\deep'}
    assert sorted(f for _d, f in DestStub.UPLOADS) == ['a.txt', 'b.txt', 'c.txt']
    # 建目录：根 + sub + deep + 空目录 empty
    made = {(p, n) for p, n in DestStub.MKDIRS}
    assert ('D:\\inbox', 'proj') in made
    assert ('D:\\inbox\\proj', 'sub') in made
    assert ('D:\\inbox\\proj\\sub', 'deep') in made
    assert ('D:\\inbox\\proj', 'empty') in made


def test_folder_member_to_hub_lands_locally_with_empty_dir(peers, monkeypatch, tmp_path):
    """成员 → 本机：browse 递归收集，本地落盘保结构，空目录照建。"""
    srcBase, _destBase = peers
    _resetStubs(srcBase)
    app = _hub(peers, monkeypatch)
    client = _client(app)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    r = _send(client, 'src', 'C:\\src', 'local', str(inbox))
    assert r.status_code == 200
    job = _poll(client, r.get_json()['job'])
    assert job['sent'] == 3 and not job['failed']
    base = inbox / 'src'
    assert (base / 'a.txt').read_bytes() == b'alpha'
    assert (base / 'sub' / 'b.txt').read_bytes() == b'beta-01'
    assert (base / 'sub' / 'deep' / 'c.txt').read_bytes() == b'gamma'
    assert (base / 'empty').is_dir()          # 空文件夹也要建出来
    assert len(list(base.rglob('*'))) == 6    # 3 文件 + sub + deep + empty


def test_folder_member_to_member_direct_per_file(peers, monkeypatch, tmp_path):
    """成员 → 成员（dest 看得见源）：逐文件直连拉取，字节不过 hub、不走 upload。"""
    srcBase, destBase = peers
    _resetStubs(srcBase)
    DestStub.VISIBLE = [{'id': 'src', 'name': '源机', 'base': srcBase}]
    app = _hub(peers, monkeypatch)
    client = _client(app)
    r = _send(client, 'src', 'C:\\src', 'dest', 'D:\\inbox')
    assert r.status_code == 200
    job = _poll(client, r.get_json()['job'])
    assert job['sent'] == 3 and not job['failed']
    assert set(DestStub.FETCHED) == set(SRC_FILES)      # 3 个文件都是 dest 自己拉的
    assert DestStub.FETCHED['C:\\src\\sub\\deep\\c.txt'] == b'gamma'
    assert not DestStub.UPLOADS                          # hub 没做中转上传
    made = {(p, n) for p, n in DestStub.MKDIRS}         # 目录树照建
    assert ('D:\\inbox', 'src') in made and ('D:\\inbox\\src', 'empty') in made


def test_failed_file_listed_with_retry_payload(peers, monkeypatch, tmp_path):
    """单个文件下载 404：不中断整批，失败清单带相对路径/错误/源路径/目标父目录。"""
    srcBase, _destBase = peers
    _resetStubs(srcBase)
    SRC_MISSING.add('C:\\src\\gone.txt')
    app = _hub(peers, monkeypatch)
    client = _client(app)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    r = _send(client, 'src', 'C:\\src', 'local', str(inbox))
    assert r.status_code == 200
    job = _poll(client, r.get_json()['job'])
    assert job['total'] == 4 and job['sent'] == 3
    assert len(job['failed']) == 1
    fail = job['failed'][0]
    assert fail['rel'] == 'gone.txt'
    assert fail['retryable'] is True
    assert fail['srcPath'] == 'C:\\src\\gone.txt'
    assert fail['destDir'].replace('/', '\\') == str(inbox / 'src').replace('/', '\\')
    assert '404' in fail['error']
    assert (inbox / 'src' / 'a.txt').exists()          # 其余照常落盘


def test_file_count_limit_rejects_before_transfer(peers, monkeypatch, tmp_path):
    """文件数超上限：传输开始前 413 明确报错，目标端零动作。"""
    srcBase, destBase = peers
    _resetStubs(srcBase)
    from modules import files_relay_tree
    monkeypatch.setattr(files_relay_tree, 'RELAY_FOLDER_MAX_FILES', 2)
    app = _hub(peers, monkeypatch)
    client = _client(app)
    r = _send(client, 'src', 'C:\\src', 'dest', 'D:\\inbox')
    assert r.status_code == 413
    assert '文件数超过单批上限' in r.get_json()['error']
    assert not DestStub.UPLOADS and not DestStub.MKDIRS
    assert not DestStub.FETCHED


def test_total_size_limit_rejects_before_transfer(peers, monkeypatch, tmp_path):
    """总大小超上限：同样前置拦截，不静默截断。"""
    srcBase, destBase = peers
    _resetStubs(srcBase)
    from modules import files_relay_tree
    monkeypatch.setattr(files_relay_tree, 'RELAY_FOLDER_MAX_BYTES', 10)
    app = _hub(peers, monkeypatch)
    client = _client(app)
    r = _send(client, 'src', 'C:\\src', 'dest', 'D:\\inbox')
    assert r.status_code == 413
    assert '总大小超过单批上限' in r.get_json()['error']
    assert not DestStub.UPLOADS and not DestStub.MKDIRS


def test_folder_source_offline_returns_502(monkeypatch, tmp_path):
    """成员源离线：文件夹探测的 browse 连不上要 502 带原文，不是 500。"""
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    monkeypatch.setattr(config, 'getRemotes', lambda: [
        {'id': 'ghost', 'name': '幽灵机', 'base': 'http://127.0.0.1:1/',
         'token': 't', 'terminal': False, 'apps': [], 'files': True,
         'filesWrite': False, 'models': [], 'model': ''}])
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(config, 'getFederationToken', lambda: FED_TOKEN)
    app, _ = create_app()
    app.config.update(TESTING=True)
    client = _client(app)
    r = _send(client, 'ghost', 'C:\\src', 'local', str(tmp_path))
    assert r.status_code == 502
    assert '发送失败' in r.get_json()['error']
