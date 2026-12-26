# -*- coding: utf-8 -*-
"""联邦 WS 离线指令队列持久化 (Gemini P1-2): stateDir 落盘 + ACK 出队。

旧实现只活在 MemberConnection.queue 内存里: Hub 重启即丢、幽灵连接
持有队列、无 ACK (flush 即清, 成员没收到也算发过)。这里按 member_id
落盘 {scope, items:[{expire, frame}]}, scope 是成员最近一次 hello
声明 (离线入队前 check_command 鉴权用); 指令下发后保留, 成员回
result 帧 (replyTo=指令 id) 才 ACK 出队, 断连未 ACK 的下次 hello
重发 (at-least-once)。帧含任务 payload, 文件权限收紧 0600。
"""
import io
import json
import os
import threading
import time

import config

MAX_QUEUED = 100


class OfflineQueue:
    def __init__(self, path=None):
        # path 可传字符串或 callable (测试隔离/配置热改时现取)
        self._path = path
        self._lock = threading.Lock()
        # 内存缓存 + 待ACK索引 (Gemini 二次复审#3): 在线 RPC 回包走
        # ack() 时不读盘, 仅命中索引才写盘; 缓存按文件路径+stamp
        # 失效 (路径变/外部改文件时重读, ack 快路径不 stat)
        self._cache = None
        self._cache_path = None
        self._stamp = None
        self._pending_ids = set()   # {(member_id, frame_id)}

    def _file(self):
        if callable(self._path):
            return self._path()
        return self._path or config.statePath('federation-offline-queue.json')

    def _load(self):
        try:
            with io.open(self._file(), encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data):
        path = self._file()
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        tmp = path + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(data, ensure_ascii=False))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        self._cache, self._cache_path = data, path
        self._stamp = self._stat(path)
        self._rebuild_index(data)

    @staticmethod
    def _stat(path):
        try:
            st = os.stat(path)
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def _rebuild_index(self, data):
        self._pending_ids = {
            (mid, item['frame'].get('id'))
            for mid, entry in data.items() if isinstance(entry, dict)
            for item in entry.get('items') or []
            if isinstance(item, dict) and isinstance(item.get('frame'), dict)
            and item['frame'].get('id')}

    def _cached(self, check_stamp=True):
        """取缓存数据 (调用方持锁): 首次/路径变/外部改文件才读盘。"""
        path = self._file()
        if self._cache is None or path != self._cache_path or (
                check_stamp and self._stat(path) != self._stamp):
            self._cache = self._load()
            self._cache_path = path
            self._stamp = self._stat(path)
            self._rebuild_index(self._cache)
        return self._cache

    @staticmethod
    def _prune(entry, now=None):
        now = time.time() if now is None else now
        items = [i for i in (entry.get('items') or [])
                 if isinstance(i, dict) and float(i.get('expire') or 0) >= now
                 and isinstance(i.get('frame'), dict)]
        entry['items'] = items
        return items

    def remember_scope(self, member_id, scope):
        """hello 时记成员 scope: 离线入队鉴权按最近声明封顶。"""
        with self._lock:
            data = self._cached()
            entry = data.setdefault(member_id, {})
            entry['scope'] = scope
            self._prune(entry)
            self._save(data)

    def scope_for(self, member_id):
        with self._lock:
            entry = self._cached().get(member_id) or {}
            return entry.get('scope')

    def enqueue(self, member_id, expire, frame, scope=None):
        """入队并落盘; 满 (MAX_QUEUED) 返回 False。"""
        with self._lock:
            data = self._cached()
            entry = data.setdefault(member_id, {})
            if scope is not None:
                entry['scope'] = scope
            items = self._prune(entry)
            if len(items) >= MAX_QUEUED:
                self._cache = None   # prune 改了缓存未落盘, 作废重读
                return False
            items.append({'expire': expire, 'frame': frame})
            entry['items'] = items
            self._save(data)
            return True

    def items(self, member_id):
        """未过期排队指令 [(expire, frame)]; 过期顺手清掉落盘。"""
        with self._lock:
            data = self._cached()
            entry = data.get(member_id) or {}
            before = len(entry.get('items') or [])
            items = self._prune(entry)
            if len(items) != before and member_id in data:
                self._save(data)
            return [(float(i['expire']), i['frame']) for i in items]

    def ack(self, member_id, frame_id):
        """成员 result 帧确认收到/执行: 出队落盘。返回是否确有此条。
        热路径: 缓存已热且未命中待ACK索引直接返回, 不读盘不写盘
        (在线 RPC 回包绝大多数走这条); 命中才落盘。"""
        if not frame_id:
            return False
        with self._lock:
            if (member_id, frame_id) not in self._pending_ids and \
                    self._cache is not None and \
                    self._file() == self._cache_path:
                return False
            data = self._cached(check_stamp=False)
            if (member_id, frame_id) not in self._pending_ids:
                return False
            entry = data.get(member_id) or {}
            items = self._prune(entry)
            kept = [i for i in items if i['frame'].get('id') != frame_id]
            if len(kept) == len(items):
                return False
            entry['items'] = kept
            data[member_id] = entry
            self._save(data)
            return True

    def clear(self, member_id):
        """删成员: 队列与 scope 一并清掉, 不留幽灵条目。"""
        with self._lock:
            data = self._cached()
            if data.pop(member_id, None) is not None:
                self._save(data)

    def purge_actor(self, actor):
        """令牌吊销: 清掉该 actor 的全部排队指令 (各成员)。"""
        with self._lock:
            data = self._cached()
            changed = False
            for entry in data.values():
                items = self._prune(entry)
                kept = [i for i in items if i['frame'].get('actor') != actor]
                if len(kept) != len(items):
                    entry['items'] = kept
                    changed = True
            if changed:
                self._save(data)
            else:
                self._rebuild_index(data)   # prune 可能已删过期条目
