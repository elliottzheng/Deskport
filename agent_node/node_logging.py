# -*- coding: utf-8 -*-
"""agent_node 日志轮转（P0-B）：按大小切分 + 按天数淘汰，替代 nohup 无界追加。"""
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import threading
import time

DEFAULT_MAX_BYTES = 10 * 1024 * 1024   # 单文件 10MB
DEFAULT_BACKUP_COUNT = 3               # 最多保留 3 份轮转（上限 ~40MB）
DEFAULT_MAX_DAYS = 14                  # 轮转历史文件超过 14 天清理


def pruneOldLogs(log_path, max_days=DEFAULT_MAX_DAYS, now=None):
    """清理超过 max_days 的轮转备份文件（如 node.log.1/.2/.3），不删主日志。"""
    if max_days <= 0:
        return []
    parent = os.path.dirname(os.path.abspath(log_path))
    base = os.path.basename(log_path) + '.'
    if not os.path.isdir(parent):
        return []
    now = time.time() if now is None else float(now)
    removed = []
    for name in os.listdir(parent):
        if not name.startswith(base):
            continue
        full = os.path.join(parent, name)
        if not os.path.isfile(full):
            continue
        try:
            age_days = (now - os.path.getmtime(full)) / 86400.0
            if age_days >= max_days:
                os.unlink(full)
                removed.append(name)
        except OSError:
            pass
    return removed


class _RotatingStream:
    """把 print/BaseHTTPRequestHandler.log_message 导向 RotatingFileHandler。"""

    def __init__(self, handler, fallback=None):
        self._handler = handler
        self._fallback = fallback
        self._buf = ''
        self._lock = threading.Lock()
        self._logger = logging.getLogger('agent-node.stdio')
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        self._logger.handlers = [handler]

    def write(self, data):
        if not data:
            return 0
        text = str(data)
        with self._lock:
            self._buf += text
            while '\n' in self._buf:
                line, self._buf = self._buf.split('\n', 1)
                if line:
                    self._logger.info('%s', line)
        return len(text)

    def flush(self):
        with self._lock:
            if self._buf:
                self._logger.info('%s', self._buf)
                self._buf = ''
        try:
            self._handler.flush()
        except OSError:
            pass

    def isatty(self):
        return False


def setupRotatingLog(log_path, max_bytes=DEFAULT_MAX_BYTES,
                     backup_count=DEFAULT_BACKUP_COUNT,
                     max_days=DEFAULT_MAX_DAYS, redirect_stdio=False):
    """初始化按大小+天数轮转的日志文件；可选接管 stdout/stderr。"""
    os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
    pruneOldLogs(log_path, max_days=max_days)
    handler = RotatingFileHandler(
        log_path, maxBytes=max(1024, int(max_bytes)),
        backupCount=max(1, int(backup_count)), encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s',
                                           '%Y-%m-%d %H:%M:%S'))
    root = logging.getLogger('agent-node')
    root.setLevel(logging.INFO)
    root.handlers = [handler]
    if redirect_stdio:
        stream = _RotatingStream(handler)
        sys.stdout = stream
        sys.stderr = stream
    return handler