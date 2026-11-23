# -*- coding: utf-8 -*-
"""压缩与解压：流式 ZIP、extract、compress。

ZIP 两条来路，同一个流式出口（_ChunkSink 背压，浏览器原生落盘）：
    本机   读本地 paths；
    成员   文件页成员模式的多选打包（反馈 6eae8447）——成员白名单不含 zip，
           中枢经联邦通道逐个拉成员文件写进包（memberZipItems +
           _buildMemberZip），不在任何一端落临时文件。
"""
import os
import queue
import re
import shutil
import tarfile
import threading
import zipfile

import requests
from flask import Response, jsonify, request

from modules import events, federation, files_relay, files_relay_tree, fsutil
from modules.files_base import blueprint, log

ARCHIVE_EXTS = ('.zip', '.tar.gz', '.tgz', '.tar.bz2', '.tar.xz', '.tar')
_MB = 1024 * 1024

def isArchivePath(path):
    lower = path.lower()
    return lower.endswith(ARCHIVE_EXTS)


def _safeJoin(destDir, name):
    """归一化压缩包内路径, 拒绝 zip-slip (../ 绝对路径 盘符逃逸)。"""
    dest = os.path.abspath(os.path.join(destDir, name))
    if not fsutil.isUnder(dest, destDir):
        raise ValueError('压缩包内存在非法路径: ' + name)
    return dest


def _decodeZipName(info):
    """Windows 压缩的 ZIP 常为 GBK 文件名且无 UTF-8 标志位:
    zipfile 对无标志条目按 cp437 解码, 需回退 GBK 才能得到正确中文名。"""
    name = info.filename
    if not (info.flag_bits & 0x800):
        try:
            name = name.encode('cp437').decode('gbk')
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name


def _uniqueDir(base):
    parent, name = os.path.split(base)
    return fsutil.uniquePath(parent or '.', name, isDir=True, start=2, sep='')


def _guardSpace(dest, totalNeeded):
    usage = shutil.disk_usage(dest)
    if totalNeeded > usage.free - 256 * 1024 * 1024:
        raise ValueError('目标磁盘剩余空间不足')



class _ChunkSink:
    """zipfile 的写目标: 产出字节块的有界队列 (背压式)。"""

    def __init__(self, chunkSize=256 * 1024, maxQueue=8):
        self.chunks = queue.Queue(maxsize=maxQueue)
        self.error = None
        self.closed = False

    def write(self, data):
        if self.error:
            raise self.error
        while not self.closed:
            try:
                self.chunks.put(data, timeout=0.5)
                return len(data)   # zipfile 依赖 write 返回写入字节数
            except queue.Full:
                continue
        raise ConnectionAbortedError('客户端已断开')

    def close(self):
        self.closed = True
        self.chunks.put(None)

    def flush(self):
        pass


def _buildZip(sink, paths):
    try:
        with zipfile.ZipFile(sink, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for path in paths:
                if os.path.isfile(path):
                    with open(path, 'rb') as src:
                        with zf.open(os.path.basename(path), 'w') as dst:
                            shutil.copyfileobj(src, dst, 256 * 1024)
                elif os.path.isdir(path):
                    baseDir = os.path.dirname(path.rstrip('\\/'))
                    for root, _dirs, files in os.walk(path):
                        for name in files:
                            full = os.path.join(root, name)
                            arc = os.path.relpath(full, baseDir).replace('\\', '/')
                            try:
                                with open(full, 'rb') as src:
                                    with zf.open(arc, 'w') as dst:
                                        shutil.copyfileobj(src, dst, 256 * 1024)
                            except OSError:
                                continue
    except Exception as e:  # noqa: BLE001 — 磁盘错误/客户端断开, 经哨兵结束流
        sink.error = e
    finally:
        sink.close()


@blueprint.route('/api/files/extract', methods=['POST'])
def extract():
    """解压 ZIP / tar.gz / tar.bz2 / tar.xz (纯标准库)。默认解到同名文件夹。"""
    data = request.json or {}
    archive = data.get('archivePath') or ''
    if not archive or not os.path.isfile(archive):
        return jsonify({'error': '压缩包不存在'}), 404
    lower = archive.lower()
    if not isArchivePath(archive):
        return jsonify({'error': '不支持的压缩格式 (支持 zip / tar.gz / tar.bz2 / tar.xz)'}), 400

    base = archive
    for ext in ARCHIVE_EXTS:
        if lower.endswith(ext):
            base = archive[:-len(ext)]
            break
    dest = _uniqueDir(base)

    try:
        os.makedirs(dest, exist_ok=True)
        extracted = 0
        if lower.endswith('.zip'):
            total = 0
            with zipfile.ZipFile(archive) as zf:
                for info in zf.infolist():
                    name = _decodeZipName(info)
                    target = _safeJoin(dest, name)
                    if info.is_dir():
                        os.makedirs(target, exist_ok=True)
                        continue
                    total += info.file_size
                    _guardSpace(dest, total)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with zf.open(info) as src, open(target, 'wb') as f:
                        shutil.copyfileobj(src, f, 256 * 1024)
                    extracted += 1
        else:
            mode = 'r'
            if lower.endswith('.tar.gz') or lower.endswith('.tgz'):
                mode = 'r:gz'
            elif lower.endswith('.tar.bz2'):
                mode = 'r:bz2'
            elif lower.endswith('.tar.xz'):
                mode = 'r:xz'
            with tarfile.open(archive, mode) as tf:
                # Python 3.12+ data 过滤器: 天然拒绝绝对路径/.. 逃逸与特殊设备
                tf.extractall(dest, filter='data')
                extracted = len(tf.getmembers())
        return jsonify({'ok': True, 'dest': dest, 'count': extracted})
    except (ValueError, tarfile.TarError, zipfile.BadZipFile) as e:
        shutil.rmtree(dest, ignore_errors=True)   # 失败清理半解压产物
        code = 400 if isinstance(e, ValueError) else 500
        return jsonify({'error': '解压失败: ' + str(e)}), code
    except OSError as e:
        shutil.rmtree(dest, ignore_errors=True)
        return jsonify({'error': '解压失败: ' + str(e)}), 500


@blueprint.route('/api/files/compress', methods=['POST'])
def compress():
    """把多选内容压缩为 ZIP, 保存到所在目录。"""
    data = request.json or {}
    paths = [p for p in (data.get('paths') or []) if os.path.exists(p)]
    parent = data.get('parent') or (os.path.dirname(paths[0]) if paths else '')
    name = (data.get('name') or '').strip() or 'archive'
    if not paths:
        return jsonify({'error': '没有有效的目标'}), 404
    if not parent or not os.path.isdir(parent):
        return jsonify({'error': '目标目录不存在'}), 404
    if any(c in name for c in '\\/:*?"<>|'):
        return jsonify({'error': '名称含非法字符'}), 400
    if not name.lower().endswith('.zip'):
        name += '.zip'
    dest = os.path.join(parent, name)
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(parent, '%s(%d).zip' % (name[:-4], n))
        n += 1
    try:
        with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for path in paths:
                if os.path.isfile(path):
                    zf.write(path, os.path.basename(path))
                elif os.path.isdir(path):
                    baseDir = os.path.dirname(path.rstrip('\\/'))
                    for root, _dirs, files in os.walk(path):
                        for fname in files:
                            full = os.path.join(root, fname)
                            zf.write(full, os.path.relpath(full, baseDir).replace('\\', '/'))
        return jsonify({'ok': True, 'path': dest})
    except OSError as e:
        if os.path.isfile(dest):
            try:
                os.remove(dest)
            except OSError:
                pass
        return jsonify({'error': str(e)}), 500



class StreamingZipJob:
    """有界队列的流式 ZIP 任务：路由只负责 HTTP，压缩线程由本类管理。

    build(sink, payload) 默认读本地 paths；成员打包传 _buildMemberZip。"""

    def __init__(self, payload, build=_buildZip):
        self.payload = payload
        self.build = build
        self.sink = _ChunkSink()
        self.builder = None

    def start(self):
        self.builder = threading.Thread(target=self.build, args=(self.sink, self.payload),
                                        daemon=True)
        self.builder.start()

    def chunks(self):
        while True:
            chunk = self.sink.chunks.get()
            if chunk is None:
                return
            yield chunk

    def close(self):
        self.sink.closed = True
        while True:
            try:
                if self.sink.chunks.get(timeout=0.1) is None:
                    break
            except queue.Empty:
                if not self.builder or not self.builder.is_alive():
                    break
        if self.builder:
            self.builder.join()
        if self.sink.error is not None and not isinstance(self.sink.error, ConnectionAbortedError):
            log.warning('zip 流中断: %r', self.sink.error)


# ---- 成员多选打包（文件页成员模式）----

class MemberZipError(Exception):
    """成员打包前置失败（目录不可读/超限），按 status 转 HTTP。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _splitMemberPath(path):
    """成员绝对路径 → (父目录, 末段)；分隔符按路径自带的判（Windows 成员带 \\）。"""
    stem = str(path or '').rstrip('\\/')
    for sep in ('\\', '/'):
        if sep in stem:
            parent, name = stem.rsplit(sep, 1)
            return parent or sep, name
    return '', stem


def memberZipItems(remote, paths):
    """中枢选中的成员路径 → [(压缩包内路径, 成员绝对路径, 大小)]。

    类型以成员自己的目录列表为准（不信前端报的），同一父目录只列一次；
    文件夹交给 files_relay_tree.collectMember 递归。文件数/总大小超过
    文件夹发送的同一组上限时在开始传输前报错。
    """
    items, listed = [], {}
    for path in paths:
        parent, name = _splitMemberPath(path)
        if parent not in listed:
            resp = files_relay.memberRequest(remote, 'GET', '/api/files',
                                             params={'path': parent, 'hidden': '1'})
            if resp.status_code != 200:
                raise MemberZipError('成员 %s 读取目录失败（HTTP %d）'
                                     % (remote['name'], resp.status_code), 502)
            listed[parent] = {str(e.get('name')): e
                              for e in resp.json().get('entries') or []}
        entry = listed[parent].get(name)
        if entry is not None and entry.get('type') in ('folder', 'drive'):
            files, _dirs, errors = files_relay_tree.collectMember(remote, path)
            if errors and not files:
                raise MemberZipError(errors[0][1], 502)
            items += [('%s/%s' % (name, rel), absPath, size)
                      for absPath, rel, size in files]
        else:
            items.append((name, path, int((entry or {}).get('size') or 0)))
    maxFiles = files_relay_tree.RELAY_FOLDER_MAX_FILES
    maxBytes = files_relay_tree.RELAY_FOLDER_MAX_BYTES
    total = sum(size for _arc, _path, size in items)
    if len(items) > maxFiles:
        raise MemberZipError('选中的内容共 %d 个文件，超过单次打包上限 %d 个'
                             % (len(items), maxFiles), 413)
    if total > maxBytes:
        raise MemberZipError('选中的内容共 %dMB，超过单次打包上限 %dMB'
                             % (total // _MB, maxBytes // _MB), 413)
    return items


def memberZipName(remote, paths):
    """包名 <成员名>-<单选项名 | 所在目录名 | files>.zip；文件名非法字符换 _。"""
    member = re.sub(r'[\\/:*?"<>|]', '_', str(remote.get('name') or '').strip()) or 'member'
    parent, name = _splitMemberPath(paths[0])
    base = name if len(paths) == 1 else _splitMemberPath(parent)[1]
    if not base or ':' in base:            # 盘符根（C:）一类的多选项没有目录名可用
        base = 'files'
    base = re.sub(r'[\\/:*?"<>|]', '_', base)
    return '%s-%s.zip' % (member, base)


def _memberStream(session, remote, path):
    """成员文件下载流：只带成员令牌（与 files_relay 同一通道，不在成员端落联邦审计）。"""
    resp = session.get(remote['base'] + '/api/files/download',
                       params={'path': path},
                       headers={'X-Deskport-Token': remote['token']},
                       stream=True, allow_redirects=False,
                       timeout=(files_relay.CONNECT_TIMEOUT, None))
    if resp.status_code != 200:
        resp.close()
        raise OSError('成员下载失败（HTTP %d）' % resp.status_code)
    return resp


def _buildMemberZip(sink, task):
    """逐个拉成员文件写进 zip；单个失败不中断整批，失败清单附在包内。"""
    remote, items, session = task
    try:
        failed = []
        with zipfile.ZipFile(sink, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for arc, path, _size in items:
                try:
                    src = _memberStream(session, remote, path)
                    with src, zf.open(arc, 'w') as dst:
                        for chunk in src.iter_content(256 * 1024):
                            if chunk:
                                dst.write(chunk)
                except (requests.RequestException, OSError) as e:
                    if sink.closed:
                        raise                # 客户端已断开：别再逐个试剩下的
                    failed.append('%s\t%s' % (arc, e))
            if failed:
                zf.writestr('_下载失败清单.txt',
                            '以下文件没能从成员拉下来，请单独重试：\n' + '\n'.join(failed))
    except Exception as e:  # noqa: BLE001 — 同 _buildZip，经哨兵结束流
        sink.error = e
    finally:
        session.close()
        sink.close()


def _zipResponse(job, zipName):
    def generate():
        job.start()
        try:
            yield from job.chunks()
        finally:
            job.close()

    headers = {'Content-Disposition': "attachment; filename*=UTF-8''" + zipName,
               'X-Content-Type-Options': 'nosniff'}
    return Response(generate(), mimetype='application/zip', headers=headers)


def _memberZip(mid, paths):
    """成员多选打包的 HTTP 面：成员存在与 files 开关已在 files_federation 的
    before_request 判过（zip 不转发，放行到本路由）。"""
    remote = federation.findRemote(mid)
    ip = request.remote_addr or ''
    try:
        items = memberZipItems(remote, paths)
    except requests.RequestException:
        events.log('files.federation', remote['name'], 'fail', 'zip actor=%s' % ip, ip)
        return jsonify({'error': '成员 %s 离线' % remote['name']}), 502
    except MemberZipError as e:
        events.log('files.federation', remote['name'], str(e.status),
                   'zip actor=%s %s' % (ip, e), ip)
        return jsonify({'error': str(e)}), e.status
    events.log('files.federation', remote['name'], 'ok',
               'zip %d 个文件 actor=%s' % (len(items), ip), ip)
    job = StreamingZipJob((remote, items, requests.Session()), build=_buildMemberZip)
    return _zipResponse(job, memberZipName(remote, paths))


@blueprint.route('/api/files/zip', methods=['POST'])
def zipDownload():
    data = request.get_json(force=True, silent=True) or {}
    # 表单编码也收：前端移动端打包走隐藏表单 POST（浏览器原生流式落盘），
    # fetch+blob 整包缓冲在手机上扛不住大文件夹——11-17 主人报「下载文件夹
    # zip 不起作用」，服务端实测 200，是客户端缓冲败了
    paths = data.get('paths') or request.values.getlist('paths') or []
    paths = [p for p in paths if p]
    if not paths:
        return jsonify({'error': '没有有效的目标'}), 404
    # 成员模式：machine 走 query 或表单域（JSON body 里的已被联邦守卫剥掉）
    mid = request.values.get('machine') or ''
    if mid:
        return _memberZip(mid, paths)
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return jsonify({'error': '没有有效的目标'}), 404
    baseName = os.path.basename(paths[0].rstrip('\\/')) or 'download'
    zipName = (baseName if len(paths) == 1 else 'files') + '.zip'
    return _zipResponse(StreamingZipJob(paths), zipName)
