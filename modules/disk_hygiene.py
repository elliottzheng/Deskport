# -*- coding: utf-8 -*-
"""磁盘空间卫生与只读体积诊断（P0-B）。

设计硬约束（2026-12-27 拍板）：
- plugins/ 及其子目录（如 plugins/office）绝不自动删除，仅在 diskUsage 报告。
- agent_tasks.json.pre-migration-*.bak 绝不自动删除，仅报告。
- 活跃任务（非终态）日志、被占用的 Windows 文件、正在推送/应用的 fed-update
  目录或包绝不误删。
"""
import gzip
import json
import logging
import os
import shutil
import time

import config

log = logging.getLogger('disk-hygiene')

TERMINAL_STATES = frozenset({'closed', 'cancelled', 'failed', 'interrupted'})
HYGIENE_INTERVAL_SEC = 6 * 3600
BOOT_DELAY_SEC = 300
_lastRunAt = 0.0
_startedAt = time.time()


def _dirStats(path):
    total, count = 0, 0
    if not os.path.isdir(path):
        return 0, 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
                count += 1
            except OSError:
                pass
    return total, count


def diskUsage(state_dir=None):
    """只读统计 stateDir 各目录与大文件体积（含 plugins/<id> 明细）。"""
    root = state_dir or config.stateDir()
    dirs = {}
    for name in ('plugins', 'agent_logs', 'fed-update', 'thumbs',
                 'workitem_logs', 'lead_inbox'):
        b, c = _dirStats(os.path.join(root, name))
        dirs[name] = {'bytes': b, 'files': c}
    pluginSubs = {}
    pdir = os.path.join(root, 'plugins')
    if os.path.isdir(pdir):
        for entry in sorted(os.listdir(pdir)):
            full = os.path.join(pdir, entry)
            if os.path.isdir(full):
                b, c = _dirStats(full)
                pluginSubs[entry] = {'bytes': b, 'files': c}
    untouched = []
    if os.path.isdir(root):
        for fn in sorted(os.listdir(root)):
            if '.pre-migration-' in fn and fn.endswith('.bak'):
                try:
                    sz = os.path.getsize(os.path.join(root, fn))
                except OSError:
                    sz = 0
                untouched.append({'name': fn, 'bytes': sz,
                                  'reason': 'manual-only'})
    return {'stateDir': root, 'dirs': dirs, 'plugins': pluginSubs,
            'untouched': untouched}


def pruneFedUpdate(state_dir=None, current_build='', keep=2, dry_run=False,
                   now=None):
    """清理 fed-update/ 下过期 backup-*/staging-* 目录与旧 bundle-*.zip。"""
    root = state_dir or config.stateDir()
    upd = os.path.join(root, 'fed-update')
    res = {'removed': [], 'bytes': 0, 'skipped': []}
    if not os.path.isdir(upd):
        return res
    now = time.time() if now is None else float(now)
    # 成员侧正在运行 fed_apply 时禁止清理目录
    running = False
    statusPath = os.path.join(upd, 'status.json')
    if os.path.isfile(statusPath):
        try:
            with open(statusPath, 'r', encoding='utf-8') as f:
                running = (json.load(f) or {}).get('state') == 'running'
        except (OSError, ValueError):
            running = True
    if not running:
        for prefix in ('backup-', 'staging-'):
            dirs = []
            for name in os.listdir(upd):
                full = os.path.join(upd, name)
                if name.startswith(prefix) and os.path.isdir(full):
                    try:
                        mt = os.path.getmtime(full)
                    except OSError:
                        mt = 0
                    dirs.append((mt, name, full))
            dirs.sort(key=lambda x: (x[0], x[1]), reverse=True)
            for _mt, name, full in dirs[max(0, int(keep)):]:
                sz, _ = _dirStats(full)
                if not dry_run:
                    try:
                        shutil.rmtree(full)
                    except OSError:
                        res['skipped'].append(name)
                        continue
                res['removed'].append(name)
                res['bytes'] += sz
    # Hub 侧旧 bundle-*.zip：保留当前 build + 最近 keep 个，跳过 .tmp 与 10min 内
    bundles = []
    for name in os.listdir(upd):
        if not (name.startswith('bundle-') and name.endswith('.zip')):
            continue
        full = os.path.join(upd, name)
        if not os.path.isfile(full):
            continue
        if current_build and current_build in name:
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        if now - st.st_mtime < 600:
            res['skipped'].append(name)
            continue
        bundles.append((st.st_mtime, name, full, st.st_size))
    bundles.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for _mt, name, full, sz in bundles[max(0, int(keep)):]:
        if not dry_run:
            try:
                os.unlink(full)
            except OSError:
                res['skipped'].append(name)
                continue
        res['removed'].append(name)
        res['bytes'] += sz
    return res


def pruneAgentLogs(state_dir=None, tasks_by_id=None, compress_days=7,
                   delete_days=30, max_bytes=200 * 1024 * 1024,
                   min_compress_bytes=1024 * 1024, dry_run=False, now=None):
    """清理/压缩终态任务 agent_logs：>7d 且 >1MB gzip，>30d 或超 200MB 淘汰。"""
    root = state_dir or config.stateDir()
    ldir = os.path.join(root, 'agent_logs')
    res = {'compressed': [], 'removed': [], 'bytesSaved': 0, 'skipped': []}
    if not os.path.isdir(ldir):
        return res
    now = time.time() if now is None else float(now)
    tasks = tasks_by_id or {}
    survivors = []
    for name in sorted(os.listdir(ldir)):
        if not (name.endswith('.jsonl') or name.endswith('.jsonl.gz')):
            continue
        full = os.path.join(ldir, name)
        if not os.path.isfile(full):
            continue
        tid = name[:-9] if name.endswith('.jsonl.gz') else name[:-6]
        task = tasks.get(tid)
        if task is not None and (task.get('status') or '') not in TERMINAL_STATES:
            res['skipped'].append(name)
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        refTs = float((task or {}).get('endedAt') or st.st_mtime)
        ageDays = max(0.0, (now - refTs) / 86400.0)
        if ageDays >= delete_days:
            if not dry_run:
                try:
                    os.unlink(full)
                except OSError:
                    res['skipped'].append(name)
                    continue
            res['removed'].append(name)
            res['bytesSaved'] += st.st_size
            continue
        if (name.endswith('.jsonl') and ageDays >= compress_days
                and st.st_size >= min_compress_bytes):
            gz = full + '.gz'
            if dry_run:
                res['compressed'].append(name)
                survivors.append((refTs, name, full, st.st_size))
                continue
            try:
                tmp = gz + '.tmp'
                with open(full, 'rb') as src, gzip.open(tmp, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(tmp, gz)
                gzSize = os.path.getsize(gz)
                os.unlink(full)
                res['compressed'].append(name)
                res['bytesSaved'] += max(0, st.st_size - gzSize)
                survivors.append((refTs, name + '.gz', gz, gzSize))
            except OSError:
                res['skipped'].append(name)
            continue
        survivors.append((refTs, name, full, st.st_size))
    total = sum(x[3] for x in survivors)
    if max_bytes and total > max_bytes:
        survivors.sort(key=lambda x: x[0])
        for _ts, name, full, sz in survivors:
            if total <= max_bytes:
                break
            if not dry_run:
                try:
                    os.unlink(full)
                except OSError:
                    res['skipped'].append(name)
                    continue
            res['removed'].append(name)
            res['bytesSaved'] += sz
            total -= sz
    return res


def pruneThumbs(state_dir=None, max_days=14, max_bytes=50 * 1024 * 1024,
                dry_run=False, now=None):
    root = state_dir or config.stateDir()
    tdir = os.path.join(root, 'thumbs')
    res = {'removed': [], 'bytes': 0}
    if not os.path.isdir(tdir):
        return res
    now = time.time() if now is None else float(now)
    items = []
    for name in os.listdir(tdir):
        full = os.path.join(tdir, name)
        if not os.path.isfile(full):
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        if (now - st.st_mtime) / 86400.0 >= max_days:
            if not dry_run:
                try:
                    os.unlink(full)
                except OSError:
                    continue
            res['removed'].append(name)
            res['bytes'] += st.st_size
        else:
            items.append((st.st_mtime, name, full, st.st_size))
    total = sum(x[3] for x in items)
    if max_bytes and total > max_bytes:
        items.sort(key=lambda x: x[0])
        for _mt, name, full, sz in items:
            if total <= max_bytes:
                break
            if not dry_run:
                try:
                    os.unlink(full)
                except OSError:
                    continue
            res['removed'].append(name)
            res['bytes'] += sz
            total -= sz
    return res


def pruneWorkitemLogs(state_dir=None, active_wids=None, max_days=30,
                      tmp_hours=24, dry_run=False, now=None):
    root = state_dir or config.stateDir()
    wdir = os.path.join(root, 'workitem_logs')
    res = {'removed': [], 'bytes': 0}
    if not os.path.isdir(wdir):
        return res
    now = time.time() if now is None else float(now)
    active = set(active_wids or ())
    for name in os.listdir(wdir):
        full = os.path.join(wdir, name)
        if name == 'tmp' and os.path.isdir(full):
            for sub in os.listdir(full):
                sfull = os.path.join(full, sub)
                try:
                    mt = os.path.getmtime(sfull)
                except OSError:
                    continue
                if (now - mt) / 3600.0 >= tmp_hours:
                    sz = _dirStats(sfull)[0] if os.path.isdir(sfull) else (
                        os.path.getsize(sfull) if os.path.isfile(sfull) else 0)
                    if not dry_run:
                        try:
                            shutil.rmtree(sfull) if os.path.isdir(sfull) else os.unlink(sfull)
                        except OSError:
                            continue
                    res['removed'].append('tmp/' + sub)
                    res['bytes'] += sz
            continue
        if not (name.endswith('.log') and os.path.isfile(full)):
            continue
        wid = name[:-4]
        if wid in active:
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        if (now - st.st_mtime) / 86400.0 >= max_days:
            if not dry_run:
                try:
                    os.unlink(full)
                except OSError:
                    continue
            res['removed'].append(name)
            res['bytes'] += st.st_size
    return res


def pruneOrphanTmp(state_dir=None, max_days=7, dry_run=False, now=None):
    """清理 stateDir 根目录遗留的 .tasks-*.tmp / .tmp-*.json 孤儿文件。"""
    root = state_dir or config.stateDir()
    res = {'removed': [], 'bytes': 0}
    if not os.path.isdir(root):
        return res
    now = time.time() if now is None else float(now)
    for name in os.listdir(root):
        isOrphan = ((name.startswith('.tasks-') and name.endswith('.tmp'))
                    or (name.startswith('.tmp-') and name.endswith('.json')))
        if not isOrphan:
            continue
        full = os.path.join(root, name)
        if not os.path.isfile(full):
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        if (now - st.st_mtime) / 86400.0 >= max_days:
            if not dry_run:
                try:
                    os.unlink(full)
                except OSError:
                    continue
            res['removed'].append(name)
            res['bytes'] += st.st_size
    return res


def runOnce(state_dir=None, tasks_by_id=None, active_wids=None,
            current_build='', dry_run=False, now=None):
    """执行一次全量安全清理（plugins/ 与 .pre-migration-*.bak 绝不触碰）。"""
    return {
        'dryRun': bool(dry_run),
        'fedUpdate': pruneFedUpdate(state_dir, current_build=current_build,
                                    dry_run=dry_run, now=now),
        'agentLogs': pruneAgentLogs(state_dir, tasks_by_id=tasks_by_id,
                                    dry_run=dry_run, now=now),
        'thumbs': pruneThumbs(state_dir, dry_run=dry_run, now=now),
        'workitemLogs': pruneWorkitemLogs(state_dir, active_wids=active_wids,
                                          dry_run=dry_run, now=now),
        'orphanTmp': pruneOrphanTmp(state_dir, dry_run=dry_run, now=now),
        'pluginsUntouched': True,
    }


def tick(now=None, tasks_by_id=None, current_build=''):
    """低频巡检入口（每 6 小时最多跑一次，启动后延迟 5 分钟）。"""
    global _lastRunAt
    now = time.time() if now is None else float(now)
    if now - _startedAt < BOOT_DELAY_SEC:
        return None
    if _lastRunAt and now - _lastRunAt < HYGIENE_INTERVAL_SEC:
        return None
    _lastRunAt = now
    try:
        return runOnce(tasks_by_id=tasks_by_id, current_build=current_build,
                       dry_run=False, now=now)
    except Exception as e:
        log.warning('disk hygiene tick failed: %s', e)
        return None