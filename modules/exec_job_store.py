# -*- coding: utf-8 -*-
"""exec job 存储层：注册表/落盘/增量日志/终态落定/GC（API 与 runner 共用）。

记录与日志落状态目录 exec_jobs/<job_id>.{json,out,err}；注册表按状态
目录分键（测试换目录不串味）。加载时未终态 job 标 error/interrupted：
进程重启后输出管道已断，继续报 running 是撒谎。状态机与字段语义见
modules/agent_exec_jobs.py 头注。
"""
import json
import os
import re
import threading
import time

import config
from modules import events, state
from modules.agent_tunnel import MAX_OUTPUT_BYTES

TERMINAL = ('succeeded', 'failed', 'timed_out', 'cancelled', 'error')
MAX_TIMEOUT_SEC = 86400
DEFAULT_TIMEOUT_SEC = 600
RETENTION_SEC = 7 * 86400
MAX_JOBS = 500
MAX_CONCURRENT = 16
MAX_QUEUED = 64          # 排队上限（Neon P1-2）：满返 429，不无上限起线程
JOB_ID_RE = re.compile(r'^job_[0-9a-f]{16}$')
LOCK = threading.RLock()
SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT)
REGISTRIES = {}          # 状态目录 -> {jobId: record}（测试换目录不串味）
RUNTIME = {}             # jobId -> {cancel: Event, root: str}


def root():
    return config.statePath('exec_jobs')


def paths(root, jobId):
    base = os.path.join(root, jobId)
    return base + '.json', base + '.out', base + '.err'


def registry(root):
    """取（必要时从磁盘加载）该状态目录的 job 注册表。

    加载时未终态 job 一律标 error/interrupted：进程重启后输出管道已断，
    继续报 running 是撒谎。损坏的记录文件跳过，不拦整个注册表。
    """
    with LOCK:
        reg = REGISTRIES.get(root)
        if reg is not None:
            return reg
        reg = {}
        try:
            os.chmod(root, 0o700)   # 存量目录/文件一并收紧（P0-2）
        except OSError:
            pass
        try:
            names = os.listdir(root)
        except OSError:
            names = []
        for name in names:
            if not name.endswith('.json'):
                continue
            try:
                with open(os.path.join(root, name), encoding='utf-8') as f:
                    rec = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict) or not JOB_ID_RE.match(
                    str(rec.get('jobId') or '')):
                continue
            if rec.get('status') not in TERMINAL:
                rec.update(status='error', exitCode=None, timedOut=False,
                           finishedAt=time.time(),
                           error={'code': 'interrupted',
                                  'message': '服务重启，未终态 job 已中断'})
                persist(root, rec)
            reg[rec['jobId']] = rec
            for path in paths(root, rec['jobId']):
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
        REGISTRIES[root] = reg
        return reg


def _ensureRoot(root):
    """exec_jobs 目录 0700（Neon P0-2）：命令与输出可能含敏感内容。"""
    os.makedirs(root, mode=0o700, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass


def persist(root, rec):
    try:
        _ensureRoot(root)
        path = paths(root, rec['jobId'])[0]
        state.atomicWriteJson(path, rec)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError:
        pass            # 落盘失败不拦执行；内存注册表仍可查（重启才丢）


def public(rec):
    out = {k: rec.get(k) for k in (
        'jobId', 'status', 'node', 'cwd', 'shell', 'command', 'createdAt',
        'startedAt', 'finishedAt', 'durationMs', 'timeoutSec', 'exitCode',
        'timedOut', 'error', 'httpStatus', 'pid', 'stdoutBytes',
        'stderrBytes', 'stdoutTruncated', 'stderrTruncated')}
    out['id'] = rec['jobId']
    out['cancelBestEffort'] = bool(rec.get('cancelBestEffort'))
    return out


def ownerIdOf(agent):
    """归属键（Neon P0-2）：智能体令牌用唯一 id，绝不用可碰撞 name。

    联邦/直连票据是合成条目（id 缺失或恒为 'federation'），用
    kind+来源名作键且空名不成立；其余 kind 无稳定 id 返回 ''，
    只能靠同主管 lead 匹配。"""
    agent = agent or {}
    kind = str(agent.get('kind') or '')
    if kind in ('', 'agent'):
        return str(agent.get('id') or '')
    if kind in ('federation', 'direct-ticket'):
        name = str(agent.get('name') or '').strip()
        return '%s:%s' % (kind, name) if name else ''
    return ''


def owned(agent, rec, lead=''):
    ownerId = ownerIdOf(agent)
    if ownerId and ownerId == str(rec.get('ownerId') or ''):
        return True
    lead = lead or str((agent or {}).get('lead') or '')
    return bool(lead) and lead == str(rec.get('lead') or '')


def append(root, rec, stream, chunk):
    """增量落日志（单流 2MiB 上限）；超限丢弃后续并打 truncated。

    写盘纳入同一把 LOCK 且先写后记账（Neon P1-3）：并发读日志时
    stdoutBytes 与文件长度严格同步，不短读不错位。已终态（如先被
    cancel）丢弃迟到输出（Neon P1-4），终态后日志不再增长。"""
    if not chunk:
        return
    sizeKey, truncKey = stream + 'Bytes', stream + 'Truncated'
    path = paths(root, rec['jobId'])[1 if stream == 'stdout' else 2]
    with LOCK:
        if rec.get('status') in TERMINAL:
            return
        size = int(rec.get(sizeKey) or 0)
        if size >= MAX_OUTPUT_BYTES:
            rec[truncKey] = True
            return
        keep = chunk[:MAX_OUTPUT_BYTES - size]
        written = 0
        try:
            _ensureRoot(root)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                         | getattr(os, 'O_BINARY', 0), 0o600)
            if hasattr(os, 'fchmod'):
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            try:
                view = memoryview(keep)
                while view:
                    n = os.write(fd, view)
                    written += n
                    view = view[n:]
            finally:
                os.close(fd)
        except OSError:
            pass            # written 只计实际落盘字节，记账不撒谎
        rec[sizeKey] = size + written
        if written < len(chunk):
            rec[truncKey] = True

def finish(root, rec, status, exitCode=None, error=None, httpStatus=None):
    """终态落定；已终态（如先被 cancel）不覆盖——取消优先于回程结果。"""
    with LOCK:
        if rec.get('status') in TERMINAL:
            return False
        now = time.time()
        rec.update(status=status, exitCode=exitCode, error=error,
                   httpStatus=httpStatus, timedOut=status == 'timed_out',
                   finishedAt=now,
                   durationMs=int((now - float(rec.get('startedAt')
                                                or rec.get('createdAt')
                                                or now)) * 1000))
        persist(root, rec)
    events.log('agent.exec.job', rec['jobId'], status,
               'node=%s exit=%s' % (rec.get('node'), exitCode))
    return True


def gc(root, reg):
    now = time.time()
    terminal = sorted((r for r in reg.values()
                       if r.get('status') in TERMINAL),
                      key=lambda r: float(r.get('finishedAt') or 0))
    drop = [r for r in terminal
            if now - float(r.get('finishedAt') or 0) > RETENTION_SEC]
    excess = len(reg) - len(drop) - MAX_JOBS
    if excess > 0:
        drop += [r for r in terminal if r not in drop][:excess]
    for rec in drop:
        reg.pop(rec['jobId'], None)
        for path in paths(root, rec['jobId']):
            try:
                os.unlink(path)
            except OSError:
                pass


