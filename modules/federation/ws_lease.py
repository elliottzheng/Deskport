# -*- coding: utf-8 -*-
"""联邦 WS 单活租约与顶替可观测器（P2-4）。

跟踪每个 memberId 的当前 leaseId、客户端实例标识、窗口内顶替次数与原因，
并计算退避建议 retryAfterSec，避免双实例互相顶替制造 1005 风暴。
"""
import secrets
import time

REPLACE_WINDOW_SEC = 300.0
BASE_REPLACE_BACKOFF_SEC = 5.0
MAX_REPLACE_BACKOFF_SEC = 60.0


def new_lease_id():
    return 'lease-' + secrets.token_hex(4)


class LeaseTracker:
    """单活租约与顶替统计（线程安全由调用方锁保障）。"""

    def __init__(self):
        self._records = {}   # member_id -> dict

    def register(self, member_id, instance_id='', old_conn=None, now=None):
        """登记新连接租约；若顶替旧连接，返回 (lease_id, replace_info)。"""
        now = time.time() if now is None else float(now)
        lease_id = new_lease_id()
        rec = self._records.setdefault(member_id, {
            'leaseId': '',
            'instanceId': '',
            'connectedAt': 0.0,
            'replaceCount': 0,
            'windowTs': [],
            'lastReplacedAt': 0.0,
            'lastReplaceReason': '',
            'prevLeaseId': '',
        })
        replace_info = None
        if old_conn is not None:
            old_inst = str(getattr(old_conn, 'instance_id', '') or '')
            new_inst = str(instance_id or '')
            if old_inst and new_inst and old_inst != new_inst:
                reason = 'duplicate_instance_conflict'
            elif old_inst and new_inst and old_inst == new_inst:
                reason = 'same_instance_reconnect'
            else:
                reason = 'replaced'
            win = [t for t in rec['windowTs'] if now - t < REPLACE_WINDOW_SEC]
            win.append(now)
            rec['windowTs'] = win
            rec['replaceCount'] += 1
            rec['lastReplacedAt'] = now
            rec['lastReplaceReason'] = reason
            rec['prevLeaseId'] = str(getattr(old_conn, 'lease_id', '') or '')
            retry_after = min(BASE_REPLACE_BACKOFF_SEC * len(win),
                              MAX_REPLACE_BACKOFF_SEC)
            replace_info = {
                'reason': reason,
                'prevLeaseId': rec['prevLeaseId'],
                'newLeaseId': lease_id,
                'replaceCount': rec['replaceCount'],
                'windowCount': len(win),
                'retryAfterSec': round(retry_after, 1),
            }
        rec['leaseId'] = lease_id
        rec['instanceId'] = str(instance_id or '')
        rec['connectedAt'] = now
        return lease_id, replace_info

    def info(self, member_id):
        rec = self._records.get(member_id)
        if not rec:
            return {}
        return {
            'leaseId': rec['leaseId'],
            'instanceId': rec['instanceId'],
            'connectedAt': int(rec['connectedAt']),
            'replaceCount': rec['replaceCount'],
            'lastReplacedAt': int(rec['lastReplacedAt']) if rec['lastReplacedAt'] else 0,
            'lastReplaceReason': rec['lastReplaceReason'],
        }
