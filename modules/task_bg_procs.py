# -*- coding: utf-8 -*-
"""轮末后台子进程兜底（M4：反馈 37f11d22）。

执行方把下载/长活丢进 detached 子进程就结束本轮（规程 6 禁后台，现实里仍
会发生），收工后平台看不见也回收不了。一期不做强杀（规程与现实的差距用可见
性弥补）：轮末检测「本轮 spawn 且没收走」的子进程，事件流加警告 + 任务卡挂
「后台进程 N 个在跑」计数，收工放行但后果可见。

两个检测源（都只增可见性，不拦截）：
  1. 进程扫描：客户端在本机且有真实 pid（KimiAcp stdio 形态）时，轮初记全机
     进程快照与执行端子树，轮末找「新出现且仍活着」的进程——挂在执行端子树
     下的，或父进程已死（detached 形状）的；
  2. 工具调用形状：事件流里本轮 tool 事件的参数带后台语义（run_in_background、
     裸 & 后台分隔、nohup、start /b、setsid）——远端执行点（进程在节点机上，
     平台看不见）靠它兜底。

计数在任务卡读取时再做一次存活过滤（backgroundProcs），死掉的进程不虚占。
"""
import json
import re

from modules import tasks_store as store

try:
    import psutil
except Exception:                       # 缺 psutil 时只认工具调用形状
    psutil = None

# 参数里的后台语义（对象或 JSON 字符串都查）
_BG_ARG_RE = re.compile(r'run_in_background["\']?\s*[:=]\s*["\']?(true|1|yes)',
                        re.I)
# 命令里的后台语义：裸 & 结尾（引号内数据不判，JSON 串里 & 后紧跟收尾引号）、
# nohup / start /b / setsid / --detached
_BG_CMD_RE = re.compile(r'&\s*(?:"|\}|$)|\bnohup\b|\bstart\s+/b\b|'
                        r'\bsetsid\b|--detached', re.I)


def _snapshot():
    """全机进程快照 {pid: (ppid, create_time, status)}；psutil 不可用返 {}。

    只取 pid/ppid/create_time 三个快属性（psutil 在同一次枚举里一并给出，
    不额外开进程句柄）。status 在 Windows 上要对每个进程单独 OpenProcess，
    遇到受保护/退出中的进程会长时间阻塞（实测可挂分钟级）——轮初/轮末各
    扫一遍的场景绝不能碰它；僵尸过滤由 _alive 的 is_running（快）承担。
    """
    out = {}
    if psutil is None:
        return out
    try:
        for proc in psutil.process_iter(['pid', 'ppid', 'create_time']):
            try:
                info = proc.info
                out[info['pid']] = (info.get('ppid') or 0,
                                    info.get('create_time') or 0.0,
                                    '')
            except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError,
                    TypeError):
                continue
    except Exception:
        return {}
    return out


def _subtree(rootPid, snap):
    """rootPid 的全部后代 pid（按 ppid 链 BFS；root 不在快照里返空集）。"""
    if not rootPid or rootPid not in snap:
        return set()
    children = {}
    for pid, (ppid, _ct, _st) in snap.items():
        children.setdefault(ppid, []).append(pid)
    out, queue = set(), [rootPid]
    while queue:
        for kid in children.get(queue.pop(), ()):
            if kid not in out:
                out.add(kid)
                queue.append(kid)
    return out


def _backgroundTools(events):
    """本轮 tool 事件里带后台语义的调用（名字 + callId）。"""
    out = []
    for event in events:
        if event.get('type') != 'tool':
            continue
        args = event.get('args')
        text = args if isinstance(args, str) \
            else json.dumps(args, ensure_ascii=False)
        if _BG_ARG_RE.search(text) or _BG_CMD_RE.search(text):
            out.append({'name': event.get('name') or 'tool',
                        'callId': event.get('callId') or ''})
    return out


def markBaseline(task, client):
    """轮初基线（M4）：全机进程快照 + 执行端子树。内存态（_ 前缀不进快照），
    远端执行点（pid=0）只存快照——子树为空，轮末只可能命中孤儿形状。"""
    pid = getattr(client, 'pid', 0) or 0
    snap = _snapshot()
    with store.repo.lock:
        task['_bgBaseline'] = {'at': store._now(), 'snap': snap,
                               'subtree': _subtree(pid, snap)}


def warnSurvivors(task, client, seq0):
    """轮末兜底（M4）：本轮 spawn 的子进程仍活着 → 事件流警告 + 任务卡计数。
    收工放行（一期不强杀），但后果必须可见。"""
    with store.repo.lock:
        baseline = task.pop('_bgBaseline', None) or {}
        oldSnap = baseline.get('snap') or {}
        oldSubtree = baseline.get('subtree') or set()
        events = [e for e in task.get('events') or []
                  if int(e.get('seq') or 0) > seq0]
    suspects = _backgroundTools(events)
    survivors = []
    snap = _snapshot()
    if snap and oldSnap:
        pid = getattr(client, 'pid', 0) or 0
        newSubtree = _subtree(pid, snap) - oldSubtree if pid else set()
        for pid_, (ppid, createTime, status) in snap.items():
            if pid_ in oldSnap or status == 'zombie':
                continue
            if pid_ in newSubtree \
                    or (createTime >= float(baseline.get('at') or 0) - 1
                        and ppid not in snap):
                survivors.append(pid_)
    count = len(survivors) + len(suspects)
    if count <= 0:
        with store.repo.lock:
            if task.get('backgroundProcs'):
                task['backgroundProcs'] = None
                store.repo.touch()
                store.repo.append_event(task, 'status', text='后台进程已清空')
        return
    with store.repo.lock:
        task['backgroundProcs'] = {'count': count, 'at': store._now(),
                                   'pids': survivors[:20],
                                   'tools': suspects[:10]}
        store.repo.touch()
    store.repo.append_event(
        task, 'status',
        text='本轮有 %d 个后台进程/调用在跑（detached 或未回收，%d 个进程 + '
             '%d 个后台形状调用）：收工放行但不拦截——结果文件可能还没写完，'
             '下载/汇总前先确认它们结束'
        % (count, len(survivors), len(suspects)))


def backgroundProcs(task):
    """任务卡用：后台进程计数（读取时过滤已死进程，不虚占）。

    返回 {'count': N, 'at': ...} 或 None。只读不改任务状态——清空由下一轮
    轮末检测持久化。
    """
    info = task.get('backgroundProcs')
    if not info:
        return None
    pids = info.get('pids') or []
    alive = [p for p in pids if _alive(p)]
    # 计数里非进程部分（工具调用形状的后台语义）没有 pid 可查，原样保留
    suspects = max(int(info.get('count') or 0) - len(pids), 0)
    count = len(alive) + suspects
    if count <= 0:
        return None
    return {'count': count, 'at': info.get('at') or 0}


def _alive(pid):
    if psutil is None or not pid:
        return bool(pid)      # 没 psutil：原样信任务卡记录
    try:
        # is_running 是快检查（pid + create_time 核对）；status 会在受保护
        # 进程上长时间阻塞（同 _snapshot 的教训），不用
        return psutil.Process(int(pid)).is_running()
    except Exception:
        return False
