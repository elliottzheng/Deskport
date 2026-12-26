# -*- coding: utf-8 -*-
"""RELAY-DIRECT 测试 — 成员→成员按可见性路由：直连 / 中转 / 直连失败传原文。

双桩真实 HTTP 链路：源桩伺服 /api/files/download（验源令牌），
目标桩伺服 /api/federation/summary（visiblePeers 可配）和自己模拟的
/api/files/relay（成员→本机语义：用自己配的源令牌向源桩下载）。
断言三种路由结果与「直连失败绝不悄悄改走中转」。
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

import config
from modules import events as eventsModule
from app import create_app

PATTERN = bytes(range(256)) * 4096            # 1MB 固定图案
FED_TOKEN = 'fed-tok-0001'


class SourceStub(BaseHTTPRequestHandler):
    """源成员桩：只伺服下载，验令牌，记录被谁拉了几次。"""
    TOKEN = 'tok-src'
    DOWNLOADS = []          # [{'path', 'token'}]

    def do_GET(self):
        if self.headers.get('X-Deskport-Token') != SourceStub.TOKEN:
            return self._json({'error': 'bad token'}, 403)
        if self.path.startswith('/api/files/download'):
            path = self.path.split('path=')[-1].split('&')[0]
            SourceStub.DOWNLOADS.append({'path': path,
                                         'token': self.headers.get('X-Deskport-Token')})
            if 'missing.bin' in path:
                return self._json({'error': '源文件不存在'}, 404)
            return self._bytes(PATTERN)
        return self._json({'error': 'not found'}, 404)

    def _json(self, payload, status=200):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(json.dumps(payload))))
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode('utf-8'))

    def _bytes(self, data):
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class DestStub(BaseHTTPRequestHandler):
    """目标成员桩：摘要带可见邻居（可配），relay 端点模拟成员→本机直连语义。"""
    TOKEN = 'tok-dest'
    VISIBLE = None          # None=老版本无字段; []=看得见没人; 否则列表
    SRC_BASE = ''
    FETCHED = None          # 直连拉到的字节
    UPLOADED = False        # hub 是否对它做过中转上传
    BROWSES = []            # 收到的目录浏览请求（A3 目标文件夹选择走 browse 转发）

    def do_GET(self):
        if self.headers.get('X-Deskport-Token') != DestStub.TOKEN:
            return self._json({'error': 'bad token'}, 403)
        if self.path.startswith('/api/federation/summary'):
            body = {}
            if DestStub.VISIBLE is not None:
                body['visiblePeers'] = DestStub.VISIBLE
            return self._json(body)
        if self.path.startswith('/api/files?'):
            # 目标机器的目录列表（「发送到…」对话框下拉浏览的就是这些）
            DestStub.BROWSES.append(self.path)
            return self._json({'currentPath': 'D:\\inbox', 'parentPath': 'D:\\',
                               'entries': [
                                   {'name': 'docs', 'path': 'D:\\inbox\\docs',
                                    'type': 'folder', 'size': 0, 'mtime': 1700000000,
                                    'hidden': False, 'system': False, 'readonly': False},
                                   {'name': 'D:', 'path': 'D:\\', 'type': 'drive',
                                    'size': 0, 'mtime': 0, 'hidden': False,
                                    'system': False, 'readonly': False}]})
        return self._json({'error': 'not found'}, 404)

    def do_POST(self):
        if self.headers.get('X-Deskport-Token') != DestStub.TOKEN:
            return self._json({'error': 'bad token'}, 403)
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length else b''
        if self.path.startswith('/api/files/relay'):
            # 模拟真实 dest relay（成员→本机分支）：自己向源下载
            payload = json.loads(raw or b'{}')
            resp = requests.get(
                DestStub.SRC_BASE + '/api/files/download?path=' + payload['srcPath'],
                headers={'X-Deskport-Token': SourceStub.TOKEN}, timeout=10)
            if resp.status_code != 200:
                # 真实链路此时回 502 + 报错原文
                return self._json({'error': '发送失败: 成员下载失败（HTTP %d）'
                                           % resp.status_code}, 502)
            DestStub.FETCHED = resp.content
            return self._json({'ok': True,
                               'target': payload['destDir'] + '\\' + payload['srcPath']})
        if self.path.startswith('/api/files/upload'):
            DestStub.UPLOADED = True
            return self._json({'ok': True})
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


def _entries(srcBase, destBase):
    return [
        {'id': 'src', 'name': '源机', 'base': srcBase, 'token': SourceStub.TOKEN,
         'terminal': False, 'apps': [], 'files': True, 'filesWrite': False,
         'models': [], 'model': ''},
        {'id': 'dest', 'name': '目标机', 'base': destBase, 'token': DestStub.TOKEN,
         'terminal': False, 'apps': [], 'files': True, 'filesWrite': True,
         'models': [], 'model': ''},
    ]


def _relay(hub, srcPath='data.bin'):
    return hub.post('/api/files/relay', json={
        'srcMachine': 'src', 'srcPath': srcPath,
        'destMachine': 'dest', 'destDir': 'D:\\inbox'})


def test_visible_dest_pulls_direct_bytes_bypass_hub(peers, monkeypatch):
    srcBase, destBase = peers
    audit = []
    DestStub.VISIBLE = [{'id': 'src', 'name': '源机', 'base': srcBase}]
    DestStub.FETCHED = None
    DestStub.UPLOADED = False
    SourceStub.DOWNLOADS = []
    from modules.federation import core as federation
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    monkeypatch.setattr(config, 'getRemotes', lambda: _entries(srcBase, destBase))
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(config, 'getFederationToken', lambda: FED_TOKEN)

    def capture(action, target='', result='ok', detail='', ip=''):
        audit.append({'action': action, 'detail': detail})

    monkeypatch.setattr(eventsModule, 'log', capture)
    app, _ = create_app()
    app.config.update(TESTING=True)
    with app.test_client() as hub:
        with hub.session_transaction() as sess:
            sess['authenticated'] = True
        r = _relay(hub)
    assert r.status_code == 200
    assert r.get_json()['via'] == 'direct'
    assert DestStub.FETCHED == PATTERN              # dest 自己拉到了完整字节
    assert not DestStub.UPLOADED                    # hub 没有对 dest 做中转上传
    assert len(SourceStub.DOWNLOADS) == 1           # 源只被 dest 拉了一次
    assert SourceStub.DOWNLOADS[0]['token'] == SourceStub.TOKEN
    assert '[direct]' in audit[-1]['detail']


def test_invisible_or_old_dest_relays_through_hub(peers, monkeypatch):
    srcBase, destBase = peers
    from modules.federation import core as federation
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    monkeypatch.setattr(config, 'getRemotes', lambda: _entries(srcBase, destBase))
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(config, 'getFederationToken', lambda: FED_TOKEN)
    app, _ = create_app()
    app.config.update(TESTING=True)

    # 老版本成员：摘要根本没有 visiblePeers 字段
    DestStub.VISIBLE = None
    DestStub.UPLOADED = False
    DestStub.FETCHED = None
    SourceStub.DOWNLOADS = []
    with app.test_client() as hub:
        with hub.session_transaction() as sess:
            sess['authenticated'] = True
        r = _relay(hub)
    assert r.status_code == 200
    assert r.get_json()['via'] == 'relay'
    assert DestStub.UPLOADED                        # hub 中转上传了
    assert len(SourceStub.DOWNLOADS) == 1           # 源被 hub 拉了一次

    # 新版本但看得见没人
    DestStub.VISIBLE = []
    DestStub.UPLOADED = False
    with app.test_client() as hub:
        with hub.session_transaction() as sess:
            sess['authenticated'] = True
        r = _relay(hub)
    assert r.status_code == 200
    assert r.get_json()['via'] == 'relay'
    assert DestStub.UPLOADED


def test_direct_failure_propagates_and_never_relabels(peers, monkeypatch):
    """dest 说看得见但拉取半路失败：报错原文带回，绝不改走 hub 中转。"""
    srcBase, destBase = peers
    from modules.federation import core as federation
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    monkeypatch.setattr(config, 'getRemotes', lambda: _entries(srcBase, destBase))
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(config, 'getFederationToken', lambda: FED_TOKEN)
    app, _ = create_app()
    app.config.update(TESTING=True)
    DestStub.VISIBLE = [{'id': 'src', 'name': '源机', 'base': srcBase}]
    DestStub.UPLOADED = False
    DestStub.FETCHED = None
    SourceStub.DOWNLOADS = []
    with app.test_client() as hub:
        with hub.session_transaction() as sess:
            sess['authenticated'] = True
        r = _relay(hub, srcPath='missing.bin')
    assert r.status_code == 502
    assert '成员下载失败（HTTP 404）' in r.get_json()['error']   # 原文
    assert not DestStub.UPLOADED                   # 没有悄悄改走中转
    assert len(SourceStub.DOWNLOADS) == 1          # 只有 dest 尝试过


def test_local_to_member_push_succeeds(peers, monkeypatch, tmp_path):
    """回归锁：本机→成员曾因 target 未赋值 500（传输完成却报失败）。"""
    srcBase, destBase = peers
    from modules.federation import core as federation
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    monkeypatch.setattr(config, 'getRemotes', lambda: _entries(srcBase, destBase))
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(config, 'getFederationToken', lambda: FED_TOKEN)
    app, _ = create_app()
    app.config.update(TESTING=True)
    DestStub.VISIBLE = None
    DestStub.UPLOADED = False
    local = tmp_path / 'local.bin'
    local.write_bytes(PATTERN)
    with app.test_client() as hub:
        with hub.session_transaction() as sess:
            sess['authenticated'] = True
        r = hub.post('/api/files/relay', json={
            'srcMachine': 'local', 'srcPath': str(local),
            'destMachine': 'dest', 'destDir': 'D:\\inbox'})
    assert r.status_code == 200
    assert r.get_json()['via'] == ''          # 本机→成员不标中转
    assert DestStub.UPLOADED


def test_relay_dest_folder_picker_browses_dest_machine(peers, monkeypatch):
    """A3「发送到…」目标文件夹可选：对话框对目标机器 browse 目录走同一
    联邦转发 — 成员令牌带上、machine 参数剥掉、folder/drive 条目可选。"""
    srcBase, destBase = peers
    from modules.federation import core as federation
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    monkeypatch.setattr(config, 'getRemotes', lambda: _entries(srcBase, destBase))
    monkeypatch.setattr(config, 'getBrandName', lambda: '中枢A')
    monkeypatch.setattr(config, 'getFederationToken', lambda: FED_TOKEN)
    app, _ = create_app()
    app.config.update(TESTING=True)
    DestStub.BROWSES = []
    with app.test_client() as hub:
        with hub.session_transaction() as sess:
            sess['authenticated'] = True
        r = hub.get('/api/files?path=D%3A%5Cinbox&machine=dest')
    assert r.status_code == 200
    data = r.get_json()
    assert {e['type'] for e in data['entries']} == {'folder', 'drive'}
    assert all({'name', 'path', 'type'} <= set(e) for e in data['entries'])
    assert len(DestStub.BROWSES) == 1                      # 转发到的是目标机器
    assert 'machine=' not in DestStub.BROWSES[0]           # machine 参数已剥


def test_summary_reports_visible_peers_without_token(monkeypatch):
    """成员摘要带 visiblePeers（id/名字/base），绝不含令牌。"""
    from modules import fleet
    from modules.federation import core as federation
    monkeypatch.setattr(federation, '_ensureThread', lambda force=False: None)
    monkeypatch.setattr(config, 'getRemotes', lambda: [
        {'id': 'src', 'name': '源机', 'base': 'http://10.0.0.9:6789/',
         'token': 'sekrit', 'terminal': True, 'apps': [], 'files': True,
         'filesWrite': True, 'models': [], 'model': ''}])
    s = fleet.summary()
    assert s['visiblePeers'] == [{'id': 'src', 'name': '源机',
                                  'base': 'http://10.0.0.9:6789'}]
    assert 'sekrit' not in json.dumps(s)
