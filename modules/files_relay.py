# -*- coding: utf-8 -*-
"""文件「发送到…」— hub 中转的跨机文件发送（批次 SEND-TO）。

三个方向一个端点（POST /api/files/relay）：
    本机 → 成员    hub 直推（联邦上传流式）
    成员 → hub     hub 拉取落本机（临时文件 + 原子改名）
    成员 → 成员    hub 拉取落 hub 临时文件，再推给目标（两跳，均服务端流）

星星拓扑不变：成员之间、成员与 hub 之间不需要互相认识，所有传输都由
hub 发起（主人 2026-11-18 拍板的方向）。门禁沿用现有两层：
源读取要求成员开了 files；目标写入要求成员开了 filesWrite 且目录落在
它的 federationRoots / allowAllWrite 内——违反即把成员的 403 原文带回。

不做静默降级：任何一跳失败，任务失败并带回明确的错误文本；
本地目标先写临时文件再 os.replace（不留半成品）；远端目标依赖
成员上传自身的原子落盘与重名 (2) 幂等。
"""
import logging
import os
import re
import tempfile

import requests
from flask import Blueprint, jsonify, request

import config
from modules import federation, fsutil

log = logging.getLogger('files-relay')

blueprint = Blueprint('files_relay', __name__)

CONNECT_TIMEOUT = 10
RELAY_TIMEOUT = 3600          # 大文件：读侧不限时（成员上传自身有上限语义）
_BAD_NAME = re.compile(r'[\\/:*?"<>|]')


def _safeName(name):
    """纯文件名（≤120 字符，去路径分隔与非法字符）；不合法返回 ''。"""
    name = os.path.basename(str(name or '').replace('\\', '/'))
    name = name.strip()
    if not name or len(name) > 120 or _BAD_NAME.search(name):
        return ''
    return name


def _remoteByMachine(machine):
    """执行点名字 → remotes 条目；local/空 返回 None。"""
    text = str(machine or '').strip()
    if not text or text == 'local':
        return None
    remote = federation.findRemote(text)
    if remote is None:
        raise ValueError('联邦成员不存在: %s' % text)
    if not remote.get('files'):
        raise ValueError('成员 %s 未开放文件浏览（remotes.files）'
                         % (remote.get('name') or text))
    return remote


def _memberUrl(remote, path, params):
    query = '&'.join('%s=%s' % (k, requests.utils.quote(str(v), safe=''))
                     for k, v in params.items())
    return '%s/api/files/%s?%s' % (remote.get('base') or '', path.lstrip('/'), query)


def _memberHeaders(remote):
    return {'X-Deskport-Token': remote.get('token') or ''}


def _memberDownload(remote, path):
    """成员文件下载流（requests 响应，iter_content 逐块读）。"""
    resp = requests.get(_memberUrl(remote, 'download', {'path': path}),
                        headers=_memberHeaders(remote), stream=True,
                        allow_redirects=False, timeout=(CONNECT_TIMEOUT, None))
    if resp.status_code == 403:
        detail = ''
        try:
            detail = (resp.json().get('error') or '')[:300]
        except ValueError:
            pass
        raise PermissionError(detail or '成员拒绝读取')
    if resp.status_code != 200:
        raise RuntimeError('成员下载失败（HTTP %d）' % resp.status_code)
    return resp


def _memberUpload(remote, destDir, name, fileobj):
    """推到成员的上传端点（multipart；成员负责重名 (2) 与原子落盘）。"""
    files = {'file': (name, fileobj)}
    data = {'path': destDir, 'execute': 'false', 'tempdir': 'false'}
    resp = requests.post(_memberUrl(remote, 'upload', {}),
                         headers=_memberHeaders(remote), data=data,
                         files=files, allow_redirects=False,
                         timeout=(CONNECT_TIMEOUT, RELAY_TIMEOUT))
    if resp.status_code == 403:
        detail = ''
        try:
            detail = (resp.json().get('error') or '')[:300]
        except ValueError:
            pass
        raise PermissionError(detail or '成员拒绝写入')
    if resp.status_code != 200:
        try:
            detail = (resp.json().get('error') or '')[:300]
        except ValueError:
            detail = resp.text[:300]
        raise RuntimeError('成员上传失败（HTTP %d）: %s' % (resp.status_code, detail))


def _spoolMemberDownload(remote, path, spoolDir):
    """成员 → hub 临时文件（落成已知大小，才能 multipart 推给下一跳）。"""
    resp = _memberDownload(remote, path)
    fd, tmp = tempfile.mkstemp(prefix='relay-', dir=spoolDir)
    with os.fdopen(fd, 'wb') as out:
        for chunk in resp.iter_content(256 * 1024):
            if chunk:
                out.write(chunk)
    return tmp


def _localUnique(dir_, name):
    return fsutil.uniquePath(dir_, name, start=2, sep='')


def _localWrite(stream_iter, destDir, name):
    os.makedirs(destDir, exist_ok=True)
    target = _localUnique(destDir, name)
    tmp = target + '.relay-part'
    with open(tmp, 'wb') as out:
        for chunk in stream_iter:
            if chunk:
                out.write(chunk)
    os.replace(tmp, target)
    return target


# ---------------------------------------------------------------- 端点

@blueprint.route('/api/files/relay', methods=['POST'])
def relaySend():
    data = request.get_json(force=True, silent=True) or {}
    srcMachine = str(data.get('srcMachine') or '').strip() or 'local'
    srcPath = str(data.get('srcPath') or '').strip()
    destMachine = str(data.get('destMachine') or '').strip() or 'local'
    destDir = str(data.get('destDir') or '').strip()

    if not srcPath:
        return jsonify({'error': '缺少源文件路径'}), 400
    if not destDir:
        return jsonify({'error': '缺少目标目录'}), 400
    if srcMachine == destMachine:
        return jsonify({'error': '源与目标在同一台机器，请直接复制/粘贴'}), 400

    name = _safeName(os.path.basename(srcPath.replace('\\', '/')))
    if not name:
        name = 'relay-file'

    from modules import events
    try:
        src = _remoteByMachine(srcMachine)
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    try:
        dest = _remoteByMachine(destMachine)
        if dest is not None and not dest.get('filesWrite'):
            return jsonify({'error': '成员 %s 未开放写入（remotes.filesWrite）'
                            % (dest.get('name') or destMachine)}), 403
    except ValueError as e:
        return jsonify({'error': str(e)}), 404

    spoolDir = config.statePath('relay-spool')
    os.makedirs(spoolDir, exist_ok=True)

    srcStream = None
    try:
        if src is None:
            if not os.path.isfile(srcPath):
                return jsonify({'error': '源文件不存在: %s' % srcPath}), 404
            srcStream = open(srcPath, 'rb')

        if src is not None and dest is not None:
            # 成员 → 成员：两跳（hub 临时文件中转）
            tmp = _spoolMemberDownload(src, srcPath, spoolDir)
            try:
                with open(tmp, 'rb') as fh:
                    _memberUpload(dest, destDir, name, fh)
            finally:
                os.remove(tmp)
        elif dest is not None:
            # 本机 → 成员：本地文件直推（requests 自带 Content-Length）
            with open(srcPath, 'rb') as fh:
                _memberUpload(dest, destDir, name, fh)
        elif src is not None:
            # 成员 → 本机：流式落盘 + 原子改名
            resp = _memberDownload(src, srcPath)

            def chunks():
                for chunk in resp.iter_content(256 * 1024):
                    if chunk:
                        yield chunk
            target = _localWrite(chunks(), destDir, name)
        else:
            # 本机 → 本机：直接复制
            with open(srcPath, 'rb') as fin:
                target = _localWrite(iter(lambda: fin.read(256 * 1024), b''),
                                     destDir, name)

        events.log('files.relay', name, 'ok',
                   '%s → %s:%s' % (srcMachine, destMachine, destDir),
                   request.remote_addr or '')
        return jsonify({'ok': True, 'target': target})
    except PermissionError as e:
        events.log('files.relay', name, 'fail', str(e)[:300],
                   request.remote_addr or '')
        return jsonify({'error': str(e) or '目标成员拒绝写入'}), 403
    except (requests.RequestException, RuntimeError, OSError, ValueError) as e:
        events.log('files.relay', name, 'fail', str(e)[:300],
                   request.remote_addr or '')
        return jsonify({'error': '发送失败: %s' % e}), 502
    finally:
        if srcStream is not None:
            srcStream.close()


def register(app):
    app.register_blueprint(blueprint)
