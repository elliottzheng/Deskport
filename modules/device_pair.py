# -*- coding: utf-8 -*-
"""扫码配对 — 一次性配对码换 upload+share 设备令牌(与密码登录二选一)。

设置页已登录会话 POST /api/settings/devices/pair-code 生成二维码内容
deskport://pair?url=<base>&code=<码>; 手机扫码后 POST
/api/agent/device/pair {code, device} 直接换设备令牌, 不输密码。
配对码明文只在生成响应出现一次, 服务端只存 SHA-256 哈希, 5 分钟
过期、用后即焚; 限速与审计同设备登录(device.pair)。"""
import hmac
import secrets
import threading
import time
from urllib.parse import quote

from flask import jsonify, request

import config
from modules import device_auth, events
from modules.agent_api import SCOPE_UPLOAD_REMOTE, blueprint, tokenHash
from modules.settings import blueprint as settingsBlueprint

PAIR_CODE_TTL_SECONDS = 300
MAX_PAIR_CODES = 8
_pairCodes = {}
_pairLock = threading.Lock()


def createPairCode(allowRemoteUpload=False):
    """设置页(已登录会话)生成一次性配对码: 明文只回这一次, 服务端只存
    SHA-256 哈希; 5 分钟过期、用后即焚。返回 (code, ttl秒)。"""
    code = secrets.token_urlsafe(24)
    scopes = list(device_auth.DEVICE_SCOPES)
    if allowRemoteUpload:
        scopes.append(SCOPE_UPLOAD_REMOTE)
    now = time.time()
    with _pairLock:
        for key in [k for k, v in _pairCodes.items() if v['expiresAt'] <= now]:
            del _pairCodes[key]
        while len(_pairCodes) >= MAX_PAIR_CODES:
            del _pairCodes[min(_pairCodes, key=lambda k: _pairCodes[k]['expiresAt'])]
        _pairCodes[tokenHash(code)] = {'expiresAt': now + PAIR_CODE_TTL_SECONDS,
                                       'scopes': scopes}
    return code, PAIR_CODE_TTL_SECONDS


def _consumePairCode(code):
    """校验并消费配对码(一次性的关键: 无论后续成败先删)。命中返回
    scopes, 未命中/过期返回 None。"""
    if not code:
        return None
    digest = tokenHash(code)
    with _pairLock:
        entry = None
        for key in list(_pairCodes):
            if hmac.compare_digest(key, digest):
                entry = _pairCodes.pop(key)
                break
    if entry is None or entry['expiresAt'] <= time.time():
        return None
    return list(entry['scopes'])


@blueprint.route('/api/agent/device/pair', methods=['POST'])
def devicePair():
    ip = request.remote_addr or 'unknown'
    limited = device_auth._rateLimited(ip)
    if limited is not None:
        events.log('device.pair', '', 'locked', 'rate limited', ip)
        return limited
    data = request.get_json(force=True, silent=True) or {}
    name = device_auth._cleanDeviceName(data.get('device'))
    if name is None:
        return jsonify({'error': 'device 需为 1-%d 个字符, 不能含 < > " \' '
                                 '或换行' % device_auth.MAX_NAME}), 400
    scopes = _consumePairCode(str(data.get('code') or ''))
    if scopes is None:
        if device_auth._recordFailure(ip):
            events.log('device.lockout', 'global', 'on',
                       '10 分钟内全局失败≥%d' % device_auth.GLOBAL_MAX_FAILURES, ip)
        events.log('device.pair', name, 'fail', 'bad or expired code', ip)
        return jsonify({'error': '配对码无效或已过期, 请在设置页重新生成'}), 401
    token = secrets.token_urlsafe(32)
    with device_auth._issueLock:
        devices = device_auth._loadDevices()
        capErr = device_auth._capError(devices, name)
        if capErr is not None:
            return capErr
        createdAt = device_auth._issueDevice(devices, name, token, ip, scopes)
    targets = [{'id': t['id'], 'name': t['name']}
               for t in config.getUploadTargets()]
    events.log('device.pair', name, 'ok', 'scopes=%s' % ','.join(scopes), ip)
    return jsonify({'token': token, 'name': name, 'scopes': scopes,
                    'createdAt': createdAt, 'deviceId': device_auth._deviceIdByName(name), 'targets': targets})


@settingsBlueprint.route('/api/settings/devices/pair-code', methods=['POST'])
def createDevicePairCode():
    data = request.get_json(force=True, silent=True) or {}
    code, ttl = createPairCode(
        allowRemoteUpload=data.get('allowRemoteUpload') is True)
    base = request.host_url.rstrip('/')
    payload = 'deskport://pair?url=%s&code=%s' % (quote(base, safe=''), code)
    events.log('device.pair_code', '', 'ok', 'ttl=%ds' % ttl,
               request.remote_addr)
    return jsonify({'payload': payload, 'expiresIn': ttl})


def _resetForTests():
    with _pairLock:
        _pairCodes.clear()
