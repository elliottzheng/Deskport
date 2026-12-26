# -*- coding: utf-8 -*-
"""联邦更新包下载: Hub 一次性令牌的短时重试容错 + 成员侧拉包重试。

令牌仍绑定单成员、原过期时刻为硬上限; 首次兑换后保留 GRACE_SEC
宽限期且总兑换次数封顶 MAX_USES, 网络抖动断流的同成员可短时重拉,
过期/超次/串成员一律 403, 防令牌截获后长期重放滥用。推送结束
Hub 仍立即 revoke (fed_update._pushRemoteWs finally), 宽限只覆盖
推送窗口内的重试。
"""
import hashlib
import secrets
import threading
import time

import requests

GRACE_SEC = 180
MAX_USES = 3
TTL_SEC = 600
_lock = threading.Lock()
# token -> [member_id, path, expire, uses, grace_deadline]
TOKENS = {}


def issue(member_id, path, ttl=TTL_SEC, now=None):
    token = secrets.token_urlsafe(24)
    now = time.time() if now is None else now
    with _lock:
        for old in [t for t, e in TOKENS.items() if e[2] < now]:
            del TOKENS[old]
        TOKENS[token] = [member_id, path, now + ttl, 0, 0.0]
    return token


def revoke(token):
    with _lock:
        TOKENS.pop(token, None)


def redeem(token, member_id='', now=None):
    """兑换下载令牌: 成功返回包路径, 失败返回 '' (调用方回 403)。
    member_id 为成员自报头 (新成员带 X-Deskport-Member): 与令牌绑定
    成员不一致直接拒且不计数; 旧成员不带头按令牌本身放行。"""
    now = time.time() if now is None else now
    with _lock:
        entry = TOKENS.get(token or '')
        if entry is None:
            return ''
        member, path, expire, uses, grace = entry
        if member_id and member_id != member:
            return ''
        if now > expire or (grace and now > grace) or uses >= MAX_USES:
            del TOKENS[token]
            return ''
        entry[3] = uses + 1
        if not grace:      # 首次兑换起算宽限, 不越过原过期硬上限
            entry[4] = min(expire, now + GRACE_SEC)
        return path


def fetch_bundle(url, token, dest, max_bytes, member_id='', sha256='',
                 attempts=MAX_USES, sleep=time.sleep):
    """成员侧拉包: 断流/5xx/校验和不符时同令牌短时重试 (与 Hub 宽限
    期/次数上限对齐); 403 等确定性拒绝不重试。返回 (ok, code, error)。"""
    headers = {'X-Deskport-Download-Token': token or ''}
    if member_id:
        headers['X-Deskport-Member'] = member_id
    last = (False, 502, '拉包失败')
    for attempt in range(max(1, attempts)):
        if attempt:
            sleep(min(2 ** attempt, 8))
        try:
            with requests.get(url, stream=True, headers=headers,
                              timeout=(10, 300)) as resp:
                if resp.status_code != 200:
                    last = (False, resp.status_code,
                            '拉包失败 HTTP %d' % resp.status_code)
                    if resp.status_code < 500:
                        return last
                    continue
                size, digest = 0, hashlib.sha256()
                with open(dest, 'wb') as fh:
                    for chunk in resp.iter_content(256 * 1024):
                        size += len(chunk)
                        if size > max_bytes:
                            return False, 413, '包超过 %dMB' % (
                                max_bytes // (1024 * 1024))
                        digest.update(chunk)
                        fh.write(chunk)
        except requests.RequestException as exc:
            last = (False, 502, '拉包失败: %s' % exc)
            continue
        if sha256 and digest.hexdigest() != str(sha256).strip().lower():
            last = (False, 502, '拉包校验和不符, 重试')
            continue
        return True, 200, ''
    return last
