# -*- coding: utf-8 -*-
"""文件「发送到…」— 跨机文件发送（批次 SEND-TO；RELAY-DIRECT 直连路由）。

一个端点（POST /api/files/relay），方向由 src/dest 决定：
    本机 → 成员    hub 直推（联邦上传流式）
    成员 → hub     hub 拉取落本机（临时文件 + 原子改名）
    成员 → 成员    dest 看得见源（摘要 visiblePeers）→ hub 指挥 dest 用
                   它自己持有的源令牌直连拉取，字节不过 hub；看不见 →
                   hub 拉取落 hub 临时文件再推给目标（两跳，均服务端流）

星星拓扑不变：成员之间、成员与 hub 之间不需要互相认识，发起永远在
hub（主人 2026-11-18 拍板）。直连是 dest「本来就看得到源」时的搬运
优化，可见性探测是能力判定不是权限——门禁沿用现有两层：源读取要求
（hub 侧）files 开放 + dest 侧自己 re-check；目标写入要求 filesWrite
且落在 federationRoots / allowAllWrite 内，违反即把成员的 403 原文带回。
直连半路失败就报错原文，不悄悄改走中转（不兜底）。

文件夹（2026-11-21 反馈 cfcf34fd）：srcPath 是目录时交给
modules/files_relay_tree.py 在服务端递归收集、逐文件走本模块的
transferOne，浏览器只轮询进度任务——不在前端递归读成员文件。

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
from modules import fsutil
from modules.federation import core as federation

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


def memberRequest(remote, method, apiPath, params=None, jsonBody=None,
                  timeout=60):
    """对成员 Deskport 文件 API 的直连调用（带源令牌，不经联邦转发件）。

    文件夹 relay（files_relay_tree）与目标目录探测共用：browse 列目录、
    new-folder 建目录都在这条通道上，权限仍由成员端自己的联邦白名单判。
    返回原始 requests 响应，状态码语义由调用方解读。
    """
    url = (remote.get('base') or '') + apiPath
    if params:
        url += '?' + '&'.join('%s=%s' % (k, requests.utils.quote(str(v), safe=''))
                              for k, v in params.items())
    return requests.request(method, url, headers=_memberHeaders(remote),
                            json=jsonBody, allow_redirects=False,
                            timeout=(CONNECT_TIMEOUT, timeout))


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
    """推到成员的上传端点（multipart；成员负责重名 (2) 与原子落盘）。

    返回成员报告的落盘路径（重名 (2) 之后的真实路径；不报就空串）。
    """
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
    try:
        return str(resp.json().get('path') or '')
    except ValueError:
        return ''


def _spoolMemberDownload(remote, path, spoolDir):
    """成员 → hub 临时文件（落成已知大小，才能 multipart 推给下一跳）。"""
    resp = _memberDownload(remote, path)
    fd, tmp = tempfile.mkstemp(prefix='relay-', dir=spoolDir)
    with os.fdopen(fd, 'wb') as out:
        for chunk in resp.iter_content(256 * 1024):
            if chunk:
                out.write(chunk)
    return tmp


def _destPeers(dest):
    """问 dest 它看得见谁（[{id,name,base}]，成员摘要 visiblePeers）。

    能力探测，不是权限：结果只决定路由（直连 vs hub 中转）。探测不到
    或老版本成员没有该字段 = 空集 = 走中转 —— 那是确定性结果，不是兜底。
    """
    try:
        resp = requests.get((dest.get('base') or '') + '/api/federation/summary',
                            headers=_memberHeaders(dest), allow_redirects=False,
                            timeout=(CONNECT_TIMEOUT, 10))
        if resp.status_code != 200:
            return []
        return resp.json().get('visiblePeers') or []
    except (requests.RequestException, ValueError):
        return []


def _peerVisible(peers, src):
    """源在 dest 的可见邻居里？base 是两机配置间的稳定锚点（名字可能
    各配各的），id/名字作辅。"""
    srcBase = str(src.get('base') or '').rstrip('/')
    srcIds = {str(src.get('id') or ''), str(src.get('name') or '')} - {''}
    for p in peers:
        if not isinstance(p, dict):
            continue
        if str(p.get('base') or '').rstrip('/') and \
                str(p.get('base') or '').rstrip('/') == srcBase:
            return True
        if str(p.get('id') or '') in srcIds or str(p.get('name') or '') in srcIds:
            return True
    return False


def _memberDirectPull(dest, destMachine, src, srcPath, destDir):
    """指挥 dest 用它自己持有的源令牌直接从源拉取（字节不过 hub）。

    成员侧 /api/files/relay（批次 SEND-TO 已全联邦部署）本身就支持
    「成员→本机」：dest 的 remotes 里配有源，可见即有权。失败把成员
    报错原文带回 —— 拓扑说能直连却失败，是配置漂移或网络故障，要
    暴露，绝不半路改走 hub 中转（不兜底）。
    """
    resp = requests.post(_memberUrl(dest, 'relay', {}),
                         headers=_memberHeaders(dest),
                         json={'srcMachine': str(src.get('id') or ''),
                               'srcPath': srcPath,
                               'destMachine': 'local',
                               'destDir': destDir},
                         allow_redirects=False,
                         timeout=(CONNECT_TIMEOUT, RELAY_TIMEOUT))
    if resp.status_code != 200:
        try:
            detail = (resp.json().get('error') or '')[:300]
        except ValueError:
            detail = resp.text[:300]
        raise RuntimeError('直连拉取被 %s 拒绝（HTTP %d）: %s'
                           % (dest.get('name') or destMachine,
                              resp.status_code, detail))
    return (resp.json() or {}).get('target')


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


def transferOne(src, dest, destMachine, srcPath, destDir, name, spoolDir):
    """单文件跨机路由 —— relay 端点与文件夹任务共用的传输原语。

    src/dest 是已解析的 remotes 条目（None = 本机）。返回 (target, via)；
    失败抛 PermissionError / RuntimeError / OSError，由调用方决定记账
    方式（单文件端点整体报错；文件夹任务记进失败清单继续下一件）。
    """
    via = ''                     # 仅成员→成员标注 direct/relay；其他方向不标
    if src is not None and dest is not None:
        # 成员 → 成员：dest 看得见源就指挥 dest 直连拉取（字节不过
        # hub，批次 RELAY-DIRECT）；看不见才走 hub 两跳中转
        if _peerVisible(_destPeers(dest), src):
            via = 'direct'
            target = _memberDirectPull(dest, destMachine, src, srcPath, destDir)
        else:
            via = 'relay'
            tmp = _spoolMemberDownload(src, srcPath, spoolDir)
            try:
                with open(tmp, 'rb') as fh:
                    target = _memberUpload(dest, destDir, name, fh)
            finally:
                os.remove(tmp)
    elif dest is not None:
        # 本机 → 成员：本地文件直推（requests 自带 Content-Length）
        with open(srcPath, 'rb') as fh:
            target = _memberUpload(dest, destDir, name, fh)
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
    return target, via


def _probeFolder(src, srcPath):
    """srcPath 是不是文件夹。返回 (isFolder, errResponse)。

    本机看文件系统；成员问它的目录列表（browse 只对目录 200，对文件/
    缺失 404 —— 文件情形交给既有单文件流下载时再报具体错）。
    """
    if src is None:
        if os.path.isdir(srcPath):
            return True, None
        if os.path.isfile(srcPath):
            return False, None
        return False, (jsonify({'error': '源文件不存在: %s' % srcPath}), 404)
    resp = memberRequest(src, 'GET', '/api/files',
                         params={'path': srcPath, 'hidden': '1'}, timeout=30)
    if resp.status_code == 200:
        return True, None
    if resp.status_code == 404:
        return False, None
    return False, (jsonify({'error': '读取源目录失败（HTTP %d）: %s'
                            % (resp.status_code, srcPath)}), 502)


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

    try:
        isFolder, probeErr = _probeFolder(src, srcPath)
    except requests.RequestException as e:
        events.log('files.relay', name, 'fail', str(e)[:300],
                   request.remote_addr or '')
        return jsonify({'error': '发送失败: %s' % e}), 502
    if probeErr is not None:
        return probeErr
    if isFolder:
        from modules import files_relay_tree
        try:
            job = files_relay_tree.startFolderJob(
                src, dest, destMachine, srcPath, destDir, name,
                spoolDir, request.remote_addr or '')
        except files_relay_tree.FolderRelayError as e:
            events.log('files.relay', name, 'fail', str(e)[:300],
                       request.remote_addr or '')
            return jsonify({'error': str(e)}), e.status
        except (requests.RequestException, RuntimeError, OSError, ValueError,
                RecursionError) as e:
            events.log('files.relay', name, 'fail', str(e)[:300],
                       request.remote_addr or '')
            return jsonify({'error': '发送失败: %s' % e}), 502
        return jsonify(job)

    try:
        target, via = transferOne(src, dest, destMachine, srcPath, destDir,
                                  name, spoolDir)
        events.log('files.relay', name, 'ok',
                   '%s → %s:%s [%s]' % (srcMachine, destMachine, destDir, via),
                   request.remote_addr or '')
        return jsonify({'ok': True, 'target': target, 'via': via})
    except PermissionError as e:
        events.log('files.relay', name, 'fail', str(e)[:300],
                   request.remote_addr or '')
        return jsonify({'error': str(e) or '目标成员拒绝写入'}), 403
    except (requests.RequestException, RuntimeError, OSError, ValueError) as e:
        events.log('files.relay', name, 'fail', str(e)[:300],
                   request.remote_addr or '')
        return jsonify({'error': '发送失败: %s' % e}), 502


def register(app):
    app.register_blueprint(blueprint)
    from modules import files_relay_tree   # 函数内导入：tree 复用本模块传输原语
    files_relay_tree.register(app)
