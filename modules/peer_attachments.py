# -*- coding: utf-8 -*-
"""平级消息附件存储（Neon 审 93db610 P0-3/P0-4、P1-2/P1-3 整改）。

布局：statePath('peer_attachments/<leadId>/<batch-uuid>/<idx>-<name>')。
先落盘、后落箱：agent_peer 先 storeBatch 拿到 batch 与 meta，再
leads_inbox.append(attachments=meta) 一次原子落箱——webhook/长轮询
读到的条目必然带附件；落盘失败清理批次且不落箱，重试不重复。
旧版按 seq 建目录的条目（meta 无 batch）下载/GC 仍兼容。

磁盘治理（P0-4）：单主管配额 LEAD_QUOTA_BYTES（store 前查，超限
QuotaExceeded）；收件箱截头删被截条目的批次（removeEntryBatches）；
主管删除删整目录（removeLead，leads_store.remove 挂钩）；sweeper
周期 gcLead 做引用集 GC——不在收件箱引用集且过宽限期（在途批次
保护）的孤儿目录删除。路径一律 realpath 根边界校验，符号链接
逃逸根外即拒；文件 0600、目录 0700。
"""
import hashlib
import os
import re
import shutil
import time
import uuid

import config
from modules import state_owner

MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_ATTACHMENTS_TOTAL = 10 * 1024 * 1024
LEAD_QUOTA_BYTES = 100 * 1024 * 1024   # 单主管附件总配额
GC_GRACE_SEC = 3600                    # 孤儿宽限：在途批次先落盘后落箱
GC_INTERVAL_SEC = 600                  # sweeper 每主管 GC 节流
_LEAD_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_BATCH_RE = re.compile(r'^[0-9a-f]{32}$')
_CTYPE_RE = re.compile(r'^[\w.+-]+/[\w.+-]+$')
# 高危 MIME：浏览器可当页面/脚本执行，存储与下载一律降级 octet-stream
# （下载另带 attachment + nosniff，见 agent_peer）。
_DANGEROUS_CTYPES = frozenset({
    'text/html', 'application/xhtml+xml', 'image/svg+xml',
    'text/javascript', 'application/javascript', 'application/x-javascript',
    'text/x-html', 'application/x-html', 'text/vbscript'})
_gcAt = {}                             # leadId -> 上次 GC 时刻（节流）


class QuotaExceeded(Exception):
    """单主管附件配额超限（端点返 413）。"""


def validLeadId(leadId):
    return bool(_LEAD_ID_RE.match(str(leadId or '')))


def safeName(name):
    """文件名净化：去路径/控制字符（含 DEL）/Windows 非法字符与尾点尾空格。

    '..'、'.'、'...'、纯尾点等净化后为空或点串 → 'attachment'，
    绝不产出可穿越或 Windows 尾点别名（'a.txt.' 与 'a.txt' 同文件）。
    """
    name = os.path.basename(str(name or '').replace('\\', '/'))
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', '_', name).strip()
    name = name[:120].rstrip('. ')
    if not name or set(name) == {'.'}:
        return 'attachment'
    return name


def cleanContentType(raw):
    """contentType 净化：严格 type/subtype 全匹配（逗号等一律不放行，
    防响应头注入）；高危 MIME 降级 application/octet-stream。"""
    ctype = str(raw or '').strip().lower()[:100]
    if not _CTYPE_RE.match(ctype) or ctype in _DANGEROUS_CTYPES:
        return 'application/octet-stream'
    return ctype


def _root():
    return os.path.realpath(config.statePath('peer_attachments'))


def _within(path, root):
    path = os.path.realpath(path)
    return path == root or path.startswith(root + os.sep)


def _leadDir(leadId):
    """主管附件目录（realpath 根边界内）；leadId 非法返 None。"""
    if not validLeadId(leadId):
        return None
    root = _root()
    folder = os.path.join(root, str(leadId))
    return folder if _within(folder, root) else None


def _batchDir(leadId, batch):
    folder = _leadDir(leadId)
    if folder is None or not _BATCH_RE.match(str(batch or '')):
        return None
    target = os.path.join(folder, str(batch))
    return target if _within(target, folder) else None


def _dirBytes(folder):
    total = 0
    for dirpath, _dirs, files in os.walk(folder):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total


def leadUsage(leadId):
    folder = _leadDir(leadId)
    return _dirBytes(folder) if folder and os.path.isdir(folder) else 0


def storeBatch(leadId, files):
    """先落盘：files=[(name,ctype,bytes)] → (batch, meta)。

    meta 含 sha256+size（发送响应/收件箱条目/下载头三处同值，收发双方
    可核查完整性）；不含 downloadUrl（seq 落箱才定，端点响应时补）；任一文件写
    失败清理整批并抛 OSError，调用方不落箱。配额超限抛 QuotaExceeded
    （落盘前查，不留半批）。0 字节附件允许（口径：照存照下）。
    """
    folder = _leadDir(leadId)
    if folder is None:
        raise ValueError('lead id 非法')
    state_owner.ensureWritable('peer_attachments/%s' % leadId)
    incoming = sum(len(data) for _n, _c, data in files)
    if leadUsage(leadId) + incoming > LEAD_QUOTA_BYTES:
        raise QuotaExceeded('收方附件配额已满（单主管上限 %d 字节）'
                            % LEAD_QUOTA_BYTES)
    batch = uuid.uuid4().hex
    target = _batchDir(leadId, batch)
    meta = []
    try:
        os.makedirs(target, mode=0o700)
        try:
            os.chmod(folder, 0o700)
        except OSError:
            pass
        for idx, (name, ctype, data) in enumerate(files):
            path = os.path.join(target, '%d-%s' % (idx, safeName(name)))
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
            meta.append({'name': safeName(name),
                         'contentType': cleanContentType(ctype),
                         'size': len(data), 'batch': batch,
                         'sha256': hashlib.sha256(data).hexdigest()})
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return batch, meta


def removeBatch(leadId, batch):
    target = _batchDir(leadId, batch)
    if target:
        shutil.rmtree(target, ignore_errors=True)


def removeLead(leadId):
    """主管删除联动：整目录清理（根边界内才删）。"""
    folder = _leadDir(leadId)
    if folder and os.path.isdir(folder) and not os.path.islink(folder):
        shutil.rmtree(folder, ignore_errors=True)


def _entryBatches(entry):
    """条目引用的批次目录名集（新版 batch + 旧版 seq 目录）。"""
    names = set()
    for meta in (entry or {}).get('attachments') or []:
        if isinstance(meta, dict) and meta.get('batch'):
            names.add(str(meta['batch']))
    if names:
        return names
    if (entry or {}).get('attachments'):
        names.add(str(int(entry.get('seq') or 0)))   # 旧版 seq 目录
    return names


def removeEntryBatches(leadId, entries):
    """截头联动：删被截条目的批次目录（只删根边界内的直属子目录）。"""
    folder = _leadDir(leadId)
    if not folder:
        return
    for entry in entries or []:
        for name in _entryBatches(entry):
            if _BATCH_RE.match(name) or name.isdigit():
                target = os.path.join(folder, name)
                if _within(target, folder) and not os.path.islink(target):
                    shutil.rmtree(target, ignore_errors=True)


def gcLead(leadId, entries=None, now=None, force=False):
    """引用集 GC：删不在收件箱引用集、且过宽限期的孤儿批次目录。

    sweeper 周期调（节流 GC_INTERVAL_SEC，entries 缺省到点才读箱）；
    宽限期保护「已落盘未落箱」的在途批次。返回删掉的目录数。
    """
    now = time.time() if now is None else now
    if not force and now - _gcAt.get(str(leadId), 0) < GC_INTERVAL_SEC:
        return 0
    _gcAt[str(leadId)] = now
    if entries is None:
        from modules.lead_inbox_store import readAll
        entries = readAll(leadId)
    folder = _leadDir(leadId)
    if not folder or not os.path.isdir(folder):
        return 0
    referenced = set()
    for entry in entries or []:
        referenced |= _entryBatches(entry)
    removed = 0
    for name in os.listdir(folder):
        if name in referenced:
            continue
        target = os.path.join(folder, name)
        try:
            if os.path.islink(target) or not os.path.isdir(target):
                continue
            if now - os.path.getmtime(target) < GC_GRACE_SEC:
                continue
        except OSError:
            continue
        if _within(target, folder):
            shutil.rmtree(target, ignore_errors=True)
            removed += 1
    return removed


def resolveDownload(leadId, seq, meta, idx):
    """下载路径解析：meta.batch（新版）或 seq 目录（旧版），realpath
    根边界 + 符号链接逃逸校验；不存在/越界返 None。"""
    folder = _leadDir(leadId)
    if not folder or not isinstance(meta, dict):
        return None
    batch = str(meta.get('batch') or '')
    if batch:
        parent = _batchDir(leadId, batch)
    else:
        parent = os.path.join(folder, str(int(seq or 0)))
    if not parent or not _within(parent, folder):
        return None
    path = os.path.join(parent, '%d-%s' % (int(idx), safeName(meta.get('name'))))
    if not _within(path, parent) or os.path.islink(path) \
            or not os.path.isfile(path):
        return None
    return path
