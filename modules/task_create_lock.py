# -*- coding: utf-8 -*-
"""预分配 task id 建卡串行锁 (Dot 预验收 WS-1 并发重复投递)。

同一 requested_task_id 的建卡全程串行: 后到者等先到者落盘后走
幂等回原卡, 不双建/双启动。锁表按 id 引用计数回收。
"""
import threading
from contextlib import contextmanager

_locks = {}
_guard = threading.Lock()


@contextmanager
def serialized(requested_task_id):
    with _guard:
        lock, refs = _locks.get(requested_task_id, (None, 0))
        if lock is None:
            lock = threading.Lock()
        _locks[requested_task_id] = (lock, refs + 1)
    try:
        with lock:
            yield
    finally:
        with _guard:
            lock2, refs = _locks[requested_task_id]
            if refs <= 1:
                _locks.pop(requested_task_id, None)
            else:
                _locks[requested_task_id] = (lock2, refs - 1)
