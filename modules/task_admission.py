# -*- coding: utf-8 -*-
"""建卡准入（M5：反馈 0f41efed）：内存水位 + 执行点并发上限合一。

同机 4 个 auto 会话把可用内存打到 3.7GB/16GB，后台等待进程被宿主 OOM 杀。
可用内存低于 MEMORY_FLOOR_MB 时新的 auto/yolo 任务不放行（429 带「等待内存」
与当前水位，调用方退避重试；不建卡就不占名额，水位恢复自动开跑，不需要后台
排队器）。default/plan 有人在看，不拦。

水位读取零新依赖：优先 psutil（pyproject 已声明的既有依赖，control.py 同款
用法），缺 psutil 时 Windows 走 ctypes GlobalMemoryStatusEx、POSIX 走
sysconf；都取不到返回 None——不误伤放行。

并发上限的 429 payload 也从 tasks_api 搬来这里（存量只减不增）：满员语义
（R4-9 / 批次 P 按执行点计数）原样保留，只是构造位置下沉。
"""
import os
import time

from modules import task_node, task_title

# 可用内存水位（MB）：低于它的 auto/yolo 任务排队等待
MEMORY_FLOOR_MB = 2048
# 只拦无人值守的模式（default/plan 有人在看，放行）
GATED_MODES = ('auto', 'yolo')
# 水位读取缓存（秒）：/wait 活性摘要每事件唤醒都读，别每次都真取
MEM_CACHE_SEC = 2.0
_memCache = {'at': 0.0, 'mb': None}


def availableMB():
    """当前可用内存（MB，整数）；取不到返回 None。2 秒缓存。"""
    now = time.monotonic()
    if now - _memCache['at'] < MEM_CACHE_SEC:
        return _memCache['mb']
    value = _readAvailableMB()
    _memCache.update(at=now, mb=value)
    return value


def _readAvailableMB():
    try:
        import psutil
        return int(psutil.virtual_memory().available // (1024 * 1024))
    except Exception:
        pass
    try:
        import ctypes
        if os.name != 'nt':
            pages = os.sysconf('SC_AVPHYS_PAGES')
            pageSize = os.sysconf('SC_PAGE_SIZE')
            if pages > 0 and pageSize > 0:
                return int(pages * pageSize // (1024 * 1024))
            return None

        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong),
                        ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong),
                        ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong),
                        ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong),
                        ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return None
        return int(stat.ullAvailPhys // (1024 * 1024))
    except Exception:
        return None


def memoryError(node, mode):
    """内存水位门（M5）：auto/yolo 在可用内存低于水位时不放行。

    返回 429 payload 或 None。读不到水位（None）时放行——探测失败不该挡住
    正常派活。
    """
    if str(mode or '').lower() not in GATED_MODES:
        return None
    avail = availableMB()
    if avail is None or avail >= MEMORY_FLOOR_MB:
        return None
    return {'error': '可用内存不足（当前 %d MB < 水位 %d MB）：新 auto 任务'
                     '排队等待，水位恢复后自动放行' % (avail, MEMORY_FLOOR_MB),
            'waitingMemory': True, 'memoryMB': avail,
            'memoryFloorMB': MEMORY_FLOOR_MB, 'node': node}


def admission(node, limit, running, mode=''):
    """建卡准入：先内存水位（M5），再执行点并发上限（R4-9 / 批次 P）。

    running = 该执行点上 status=running 的任务列表（调用方已在锁内取好）。
    返回 None 放行，否则 429 payload。
    """
    mem = memoryError(node, mode)
    if mem:
        return mem
    if limit > 0 and len(running) >= limit:
        # 429 带占用明细（R4-9）；批次 P 起按执行点各自计数——满的只是这个
        # 执行点，holders 也只列该节点任务
        holders = [{'id': t['id'], 'owner': t.get('owner') or '未知',
                    'title': task_title.titleFor(t)} for t in running]
        return {'error': '执行点 %s 并发任务已达上限 %d，请稍后再试'
                         % (node, limit),
                'node': node, 'limit': limit, 'running': len(running),
                'holders': holders}
    return None


def gateStart(task):
    """启动准入（M5，runner._startTask 共用）：内存水位不足时不启动，任务
    卡落一条「等待内存」状态事件（为什么没跑必须可见）；读不到水位放行。
    返回 memoryError 的 payload 或 None（tasks_api.startTask 可原样回报）。"""
    memErr = memoryError(task_node.of(task), task.get('mode') or '')
    if memErr:
        from modules import tasks_store as store
        store.repo.append_event(
            task, 'status',
            text='等待内存：可用 %d MB < 水位 %d MB，任务未启动（水位恢复后'
                 '重新启动）' % (memErr['memoryMB'], memErr['memoryFloorMB']))
    return memErr
