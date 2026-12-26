# -*- coding: utf-8 -*-
"""联邦 WS hello challenge 池 (Gemini P2-2): 按 IP 限速 + LRU 淘汰。

旧实现只有全局 50 上限: 单一来源刷满即拒所有新成员握手 (DoS 面)。
现三层:
  - 单 IP 未用 challenge 上限 PER_IP_OUTSTANDING, 超限直接拒绝该 IP;
  - 单 IP 滚动窗口签发速率 PER_IP_RATE / RATE_WINDOW_SEC;
  - 全局池 GLOBAL_CAP, 满时 LRU 淘汰最旧未用 challenge (不再整体拒绝,
    合法成员重连总能拿到新 challenge; 被淘汰者重连重试即可)。
跟踪的 IP 数同样封顶 (LRU 淘汰最久未见 IP 的速率记录)。
challenge 一次性: take() 取出即焚, 过期视为无效。
"""
import secrets
import time
from collections import OrderedDict, deque

GLOBAL_CAP = 200
PER_IP_OUTSTANDING = 5
PER_IP_RATE = 20
RATE_WINDOW_SEC = 60
IP_TRACK_CAP = 1024
TTL_SEC = 60


class ChallengePool:
    def __init__(self, global_cap=GLOBAL_CAP,
                 per_ip_outstanding=PER_IP_OUTSTANDING,
                 per_ip_rate=PER_IP_RATE, ttl=TTL_SEC):
        self._global_cap = global_cap
        self._per_ip_outstanding = per_ip_outstanding
        self._per_ip_rate = per_ip_rate
        self._ttl = ttl
        self._pool = OrderedDict()    # challenge -> (expire, ip), LRU 序
        self._rates = OrderedDict()   # ip -> deque[签发时刻], LRU 序

    def _prune(self, now):
        expired = [c for c, (e, _ip) in self._pool.items() if e <= now]
        for c in expired:
            del self._pool[c]

    def issue(self, ip='', now=None):
        """签发 challenge; 该 IP 超限返回 '' (调用方断连)。"""
        now = time.time() if now is None else now
        ip = str(ip or 'unknown')
        self._prune(now)
        stamps = self._rates.get(ip)
        if stamps is None:
            stamps = self._rates[ip] = deque()
            while len(self._rates) > IP_TRACK_CAP:
                self._rates.popitem(last=False)
        else:
            self._rates.move_to_end(ip)
        while stamps and stamps[0] <= now - RATE_WINDOW_SEC:
            stamps.popleft()
        if len(stamps) >= self._per_ip_rate:
            return ''
        outstanding = sum(1 for _e, owner in self._pool.values()
                          if owner == ip)
        if outstanding >= self._per_ip_outstanding:
            return ''
        while len(self._pool) >= self._global_cap:
            self._pool.popitem(last=False)    # LRU 淘汰最旧未用
        challenge = secrets.token_hex(16)
        self._pool[challenge] = (now + self._ttl, ip)
        stamps.append(now)
        return challenge

    def take(self, challenge, now=None):
        """一次性消费: 存在且未过期返回 True, 取出即焚。"""
        now = time.time() if now is None else now
        item = self._pool.pop(str(challenge or ''), None)
        return bool(item and item[0] > now)

    def __len__(self):
        return len(self._pool)
