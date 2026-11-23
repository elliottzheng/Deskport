# -*- coding: utf-8 -*-
"""文件夹「发送到…」— 服务端递归收集 + 逐文件 relay + 进度任务。

需求（2026-11-21 反馈 cfcf34fd）：右键整个文件夹直接发到任意一台机器。
递归收集与逐文件传输都在 hub 服务端做，浏览器只轮询进度任务——不在
前端递归读成员文件（规格拍板）。

门禁完全复用单文件 relay 的两层：源读取 = 源端自己的校验（browse /
download 的 403/404 原文带回）；目标写入 = remotes.filesWrite + 成员
federationRoots / allowAllWrite（建目录走成员现有 /api/files/new-folder，
409 = 已存在 = 幂等成功，不新增授权面）。空目录也照源树在目标端建出。

保护：单批文件数 ≤ RELAY_FOLDER_MAX_FILES（2000）、总大小 ≤
RELAY_FOLDER_MAX_BYTES（2GB），超限在传输开始前明确报错，不静默截断。
单个文件失败不中断整批：任务结束报失败清单（带源绝对路径与目标父
目录，供前端「重试失败的」逐条走单文件 relay）。
"""
import os
import re
import threading
import time

from flask import Blueprint, jsonify, request

from modules import events, fsutil
from modules import files_relay

blueprint = Blueprint('files_relay_tree', __name__)

RELAY_FOLDER_MAX_FILES = 2000
RELAY_FOLDER_MAX_BYTES = 2 * 1024 * 1024 * 1024   # 2GB
MAX_JOBS = 12            # 进度任务只服务发起的那个页面，留最近一批即可

_JOBS = {}
_JOBS_LOCK = threading.Lock()
_JOB_SEQ = [0]

_GB = 1024 * 1024 * 1024
_MB = 1024 * 1024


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
    文件夹交给本模块 collectMember 递归。文件数/总大小超过文件夹发送的
    同一组上限时在开始传输前报错。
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
            files, _dirs, errors = collectMember(remote, path)
            if errors and not files:
                raise MemberZipError(errors[0][1], 502)
            items += [('%s/%s' % (name, rel), absPath, size)
                      for absPath, rel, size in files]
        else:
            items.append((name, path, int((entry or {}).get('size') or 0)))
    maxFiles = RELAY_FOLDER_MAX_FILES
    maxBytes = RELAY_FOLDER_MAX_BYTES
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


class FolderRelayError(Exception):
    """前置失败（超限 / 目标不可写），端点按 status 转 HTTP。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _childRel(relbase, name):
    return name if relbase in ('.', '') else relbase + '/' + name


def collectLocal(root):
    """本机目录递归收集。

    返回 (files[(绝对路径, '/'分隔相对路径, 大小)], dirs[相对路径],
    errors[(相对路径, 文本)])。os.walk 的 onerror 钩住读不了的目录，
    内容跳过、错误进清单——与单文件失败的记账方式一致。
    """
    files, dirs, errors = [], [], []

    def onerr(e):
        where = getattr(e, 'filename', '') or root
        rel = os.path.relpath(where, root).replace(os.sep, '/')
        errors.append((rel, str(getattr(e, 'strerror', None) or e)))

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerr):
        relbase = os.path.relpath(dirpath, root).replace(os.sep, '/')
        for d in sorted(dirnames):
            dirs.append(_childRel(relbase, d))
        for f in sorted(filenames):
            full = os.path.join(dirpath, f)
            try:
                size = os.stat(full).st_size
            except OSError as e:
                errors.append((_childRel(relbase, f), str(e)))
                continue
            files.append((full, _childRel(relbase, f), size))
    return files, dirs, errors


def _remoteSep(path):
    """按路径自带的分隔符判断成员的路径语义（Windows 成员浏览回来的一律带 \\）。"""
    return '\\' if '\\' in str(path or '') else '/'


def _remoteJoin(base, rel):
    """'/' 分隔的相对路径按 base 的分隔符拼进成员路径。"""
    if not rel:
        return str(base)
    sep = _remoteSep(base)
    stem = str(base).rstrip('\\/')
    return stem + sep + rel.replace('/', sep)


def collectMember(remote, root):
    """成员目录递归收集（browse 列表驱动，含隐藏/系统项）。"""
    files, dirs, errors = [], [], []

    def walk(dirAbs, relbase):
        resp = files_relay.memberRequest(remote, 'GET', '/api/files',
                                         params={'path': dirAbs, 'hidden': '1'},
                                         timeout=60)
        if resp.status_code != 200:
            errors.append((relbase or '.', '读取目录失败（HTTP %d）'
                           % resp.status_code))
            return
        try:
            entries = resp.json().get('entries') or []
        except ValueError:
            errors.append((relbase or '.', '目录列表不是合法 JSON'))
            return
        for e in entries:
            name = str(e.get('name') or '')
            if not name or name in ('.', '..'):
                continue
            rel = _childRel(relbase, name)
            if e.get('type') in ('folder', 'drive'):
                dirs.append(rel)
                walk(_remoteJoin(dirAbs, name), rel)
            else:
                try:
                    size = int(e.get('size') or 0)
                except (TypeError, ValueError):
                    size = 0
                files.append((_remoteJoin(dirAbs, name), rel, size))

    walk(root, '')
    return files, dirs, errors


def _memberNewFolder(remote, parent, name):
    """成员端建一段目录：200=新建，409=已存在（幂等成功），其余带回原文。"""
    resp = files_relay.memberRequest(remote, 'POST', '/api/files/new-folder',
                                     jsonBody={'path': parent, 'name': name},
                                     timeout=30)
    if resp.status_code in (200, 409):
        return resp.status_code, ''
    try:
        detail = (resp.json().get('error') or '')[:300]
    except ValueError:
        detail = resp.text[:300]
    return resp.status_code, detail or ('HTTP %d' % resp.status_code)


def _uniqueRemoteDirName(remote, destDir, name):
    """目标成员上给文件夹根挑不冲突的名字（name2/name3…，与本机
    fsutil.uniquePath(sep='') 及成员上传重名风格一致）。"""
    for i in range(0, 98):
        cand = name if i == 0 else '%s%d' % (name, i + 1)
        status, detail = _memberNewFolder(remote, destDir, cand)
        if status == 200:
            return cand
        if status == 409:
            continue
        raise FolderRelayError('目标目录创建失败: %s' % detail, 502)
    raise FolderRelayError('同名条目过多: %s' % name, 502)


def _parentRel(rel):
    return rel.rsplit('/', 1)[0] if '/' in rel else ''


def _newJobId():
    with _JOBS_LOCK:
        _JOB_SEQ[0] += 1
        return '%d-%d' % (int(time.time()), _JOB_SEQ[0])


def _pruneJobsLocked():
    """只清已结束的任务，跑着的绝不踢。"""
    if len(_JOBS) <= MAX_JOBS:
        return
    finished = sorted((k for k, v in _JOBS.items() if v['state'] != 'running'),
                      key=lambda k: _JOBS[k]['startedAt'])
    while len(_JOBS) > MAX_JOBS and finished:
        del _JOBS[finished.pop(0)]


def _snapshot(job):
    with _JOBS_LOCK:
        failed = [dict(item) for item in job['failed']]
        return {'ok': True, 'job': job['id'], 'state': job['state'],
                'name': job['name'], 'rootName': job['rootName'],
                'total': job['total'], 'done': job['done'],
                'sent': job['ok'], 'current': job['current'],
                'failed': failed}


def startFolderJob(src, dest, destMachine, srcPath, destDir, name,
                   spoolDir, ip):
    """收集源树 → 目标端建目录 → 起后台逐文件传输；返回任务快照。

    前置失败（超限、目标建目录被拒）抛 FolderRelayError；传输中的失败
    不在此处报——进任务的失败清单。
    """
    if src is None:
        files, dirs, errors = collectLocal(srcPath)
    else:
        files, dirs, errors = collectMember(src, srcPath)
    if len(files) > RELAY_FOLDER_MAX_FILES:
        raise FolderRelayError('文件数超过单批上限 %d（本次 %d 个），'
                               '请分批发送或先压缩' % (RELAY_FOLDER_MAX_FILES,
                                                      len(files)), 413)
    totalBytes = sum(size for _, _, size in files)
    if totalBytes > RELAY_FOLDER_MAX_BYTES:
        raise FolderRelayError('总大小超过单批上限 2GB（本次 %.1fGB），'
                               '请分批发送或先压缩' % (totalBytes / _GB), 413)

    if dest is None:
        rootDir = fsutil.uniquePath(destDir, name, isDir=True, start=2, sep='')
        os.makedirs(rootDir, exist_ok=True)
        for rel in sorted(dirs):
            os.makedirs(os.path.join(rootDir, *rel.split('/')), exist_ok=True)

        def destDirOf(rel):
            return os.path.join(rootDir, *rel.split('/')) if rel else rootDir
        rootName = os.path.basename(rootDir.rstrip('\\/'))
    else:
        rootName = _uniqueRemoteDirName(dest, destDir, name)
        rootDir = _remoteJoin(destDir, rootName)
        for rel in sorted(dirs):
            status, detail = _memberNewFolder(dest, _remoteJoin(rootDir, _parentRel(rel)),
                                              rel.rsplit('/', 1)[-1])
            if status not in (200, 409):
                raise FolderRelayError('目标目录创建失败: %s' % detail, 502)

        def destDirOf(rel):
            return _remoteJoin(rootDir, rel) if rel else rootDir

    srcName = 'local' if src is None else (src.get('name') or src.get('id') or '?')
    destName = 'local' if dest is None else (dest.get('name') or destMachine or '?')
    jobId = _newJobId()
    job = {'id': jobId, 'state': 'running', 'name': name, 'rootName': rootName,
           'total': len(files), 'done': 0, 'ok': 0, 'current': '',
           'startedAt': time.time(),
           'failed': [{'rel': rel, 'error': ('收集失败: ' + text)[:300],
                       'srcPath': '', 'destDir': '', 'retryable': False}
                      for rel, text in errors]}
    entries = [{'srcPath': absPath, 'rel': rel, 'destDir': destDirOf(_parentRel(rel)),
                'fname': rel.rsplit('/', 1)[-1]}
               for absPath, rel, _size in files]

    def run():
        for ent in entries:
            job['current'] = ent['rel']
            try:
                files_relay.transferOne(src, dest, destMachine, ent['srcPath'],
                                        ent['destDir'], ent['fname'], spoolDir)
                job['ok'] += 1
            except Exception as e:      # 单件失败记清单，不中断整批
                job['failed'].append({'rel': ent['rel'],
                                      'error': (str(e) or '传输失败')[:300],
                                      'srcPath': ent['srcPath'],
                                      'destDir': ent['destDir'],
                                      'retryable': True})
            job['done'] += 1
        job['state'] = 'done'
        job['current'] = ''
        result = 'ok' if not job['failed'] else (
            'fail' if job['ok'] == 0 else 'partial')
        events.log('files.relay', name, result,
                   '%s → %s:%s [folder] %d/%d 个文件'
                   % (srcName, destName, destDir, job['ok'], job['total']), ip)

    with _JOBS_LOCK:
        _JOBS[jobId] = job
        _pruneJobsLocked()
    threading.Thread(target=run, daemon=True,
                     name='relay-folder-' + jobId).start()
    events.log('files.relay', name, 'ok',
               '%s → %s:%s [folder] 开始，共 %d 个文件'
               % (srcName, destName, destDir, len(files)), ip)
    return _snapshot(job)


@blueprint.route('/api/files/relay-job', methods=['GET'])
def relayJobStatus():
    """文件夹发送任务的进度快照（前端 800ms 轮询）。"""
    jobId = (request.args.get('id') or '').strip()
    with _JOBS_LOCK:
        job = _JOBS.get(jobId)
    if job is None:
        return jsonify({'error': '任务不存在或已过期'}), 404
    return jsonify(_snapshot(job))


def register(app):
    app.register_blueprint(blueprint)
