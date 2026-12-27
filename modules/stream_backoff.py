# -*- coding: utf-8 -*-
"""SSE events/stream 409 客户端退避与上限判定（P2-4）。

避免旧/冲突会话在 events/stream 上高频重连制造 409 日志风暴：
- 会话已归档/消失（404 或 409 含归档/archived/gone）→ 立即停止，0 重试；
- 瞬态 409（如切换中/忙）→ 指数退避（2s/4s/8s，封顶 30s），最多重试
  STREAM_409_MAX_RETRIES 次后停止并写一条审计告警。
"""
import json

STREAM_409_MAX_RETRIES = 3
STREAM_409_BACKOFF_BASE = 2.0
STREAM_409_BACKOFF_CAP = 30.0
ARCHIVED_HINTS = ('归档', 'archived', 'gone', '不存在', '已结束')


def read_http_error_text(exc):
    try:
        raw = exc.read()
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', 'replace')
        text = str(raw or '')
        try:
            data = json.loads(text)
            if isinstance(data, dict) and data.get('error'):
                return str(data['error'])
        except ValueError:
            pass
        return text
    except Exception:
        return ''


def classify_409(body_text):
    """返回 'archived'（立即停止）或 'transient'（有限退避重试）。"""
    low = str(body_text or '').lower()
    if any(h in low for h in ARCHIVED_HINTS):
        return 'archived'
    return 'transient'


def next_409_delay(retry_index):
    """第 retry_index 次（从 1 开始）409 重试退避秒数；超上限返回 None。"""
    if retry_index > STREAM_409_MAX_RETRIES:
        return None
    return min(STREAM_409_BACKOFF_BASE * (2 ** (retry_index - 1)),
               STREAM_409_BACKOFF_CAP)
