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
        REGISTRIES[root] = reg
        return reg


def persist(root, rec):
    try:
        os.makedirs(root, exist_ok=True)
        state.atomicWriteJson(paths(root, rec['jobId'])[0], rec)
    except OSError:
        pass            # 落盘失败不拦执行；内存注册表仍可查（重启才丢）


def public(rec):
    out = {k: rec.get(k) for k in (
        'jobId', 'status', 'node', 'cwd', 'shell', 'command', 'createdAt',
        'startedAt', 'finishedAt', 'durationMs', 'timeoutSec', 'exitCode',
        'timedOut', 'error', 'httpStatus', 'pid', 'stdoutBytes',
        'stderrBytes', 'stdoutTruncated', 'stderrTruncated')}
    out['id'] = rec['jobId']
    return out


def owned(agent, rec, lead=''):
    if str(agent.get('name') or '') == str(rec.get('owner') or ''):
        return True
    lead = lead or str(agent.get('lead') or '')
    return bool(lead) and lead == str(rec.get('lead') or '')


def append(root, rec, stream, chunk):
    """增量落日志（单流 2MiB 上限）；超限丢弃后续并打 truncated。"""
    if not chunk:
        return
    sizeKey, truncKey = stream + 'Bytes', stream + 'Truncated'
    with LOCK:
        size = int(rec.get(sizeKey) or 0)
        if size >= MAX_OUTPUT_BYTES:
            rec[truncKey] = True
            return
        keep = chunk[:MAX_OUTPUT_BYTES - size]
        if len(keep) < len(chunk):
            rec[truncKey] = True
        rec[sizeKey] = size + len(keep)
    path = paths(root, rec['jobId'])[1 if stream == 'stdout' else 2]
    try:
        os.makedirs(root, exist_ok=True)
        with open(path, 'ab') as f:
            f.write(keep)
    except OSError:
        pass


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


