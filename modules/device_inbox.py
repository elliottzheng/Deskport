# -*- coding: utf-8 -*-
"""设备收件箱 + APK 自动更新清单 — 服务端往手机推文件/消息, App 拉取确认。

文件推送为主: 主管/主人把文件(新版 APK、文档、图片)或一条消息推给某台
已配对设备(或广播全部设备), App 轮询拉未确认条目、下载文件、ack 确认;
不再靠人手动传文件。更新清单是同一通道的特例: 主管发布新版 APK 的
版本号/下载地址/sha256, App 启动时比对 versionCode 决定是否提示更新。

端点(挂 agent_api 蓝图, app.py import 即随 agentApiModule 一次注册;
authGuard 对 /api/device/* 开令牌通道, 逐端点再验身份档位):
    POST /api/device/inbox            会话 Cookie 或全权(full)令牌
        multipart: file 0..10 + deviceId?/title?/body?/shareId?
        JSON:      {deviceId?, title, body?, shareId?}
        deviceId 缺省/空 = 广播全部设备; 给了必须是已配对设备 id。
        title 缺省取第一个文件名(JSON 必填)。→ {ok, item}
    GET  /api/device/inbox?deviceId=X 设备令牌(只能拉自己的; deviceId
        缺省取令牌绑定设备, 给了与令牌不一致 → 403)
        → {deviceId, items:[未确认条目, 旧→新]}
    POST /api/device/inbox/<id>/ack   设备令牌确认(幂等; 广播条目按设备
        分别确认, 一台 ack 不影响另一台) → {ok, id, ackedAt}
    GET  /api/device/inbox/<id>/download/<n>
        设备令牌(条目须发给本机或广播)/会话/全权令牌下载第 n 个文件,
        支持 Range(conditional)。条目里的 downloadUrl 即此相对路径,
        客户端拼上自己的 base 并带 X-Agent-Token 请求。
    GET  /api/device/app-update       设备令牌/会话/全权令牌
        → {versionName, versionCode, downloadUrl, sha256, notes}
        未发布过清单时回空值(versionCode=0), 轮询不报错。
    POST /api/device/app-update       仅全权令牌(主管发布; 会话也不行)
        {versionName, versionCode, downloadUrl, sha256, notes?} → 同 GET 形状

存储: 条目 statePath('device_inbox.json')、清单 statePath('app_update.json')
(stateDir 持久化, 原子写); 文件落 share 暂存区(staging.saveStagedStream,
tasks_store.taskRoot()), **不限大小**(limitBytes=0, 与 share 的
phoneUploadMaxMB 口径不同——推 APK 不能被上传上限卡住), 条目记
name/size/sha256 供 App 下载后校验。条目上限 MAX_ITEMS, 超出先清已确认
最旧条目并删其暂存文件。shareId 为不透明引用(关联的分享/任务标识),
服务端只存只回显, 不据此取文件。
审计: device.inbox.push / device.inbox.ack / device.app_update.set;
拉取轮询不写审计(避免刷爆事件流)。
"""
import hashlib
import os
import secrets
import threading
import time
from urllib.parse import urlparse

from flask import jsonify, request, send_file

import auth
import config
from modules import device_auth, events, staging, state, tasks_store
from modules.agent_api import (SCOPE_FULL, agentFromRequest, agentHasScope,
                               blueprint, onBehalfOfKwargs)

INBOX_FILE = 'device_inbox.json'
APP_UPDATE_FILE = 'app_update.json'
MAX_ITEMS = 500
MAX_FILES = 10
MAX_TITLE = 200
MAX_BODY = 4000
MAX_SHARE_ID = 128
EMPTY_UPDATE = {'versionName': '', 'versionCode': 0, 'downloadUrl': '',
                'sha256': '', 'notes': ''}

_lock = threading.Lock()   # 条目/清单读-改-写串行化(单 web 进程持有 stateDir)


# ---------------------------------------------------------------- 存储

def _loadItems():
    raw = state.readJson(config.statePath(INBOX_FILE), [])
    if not isinstance(raw, list):
        return []
    return [i for i in raw if isinstance(i, dict) and i.get('id')]


def _saveItems(items):
    state.atomicWriteJson(config.statePath(INBOX_FILE), items)


def _loadUpdate():
    raw = state.readJson(config.statePath(APP_UPDATE_FILE), {})
    if not isinstance(raw, dict):
        return dict(EMPTY_UPDATE)
    return {k: raw.get(k, EMPTY_UPDATE[k]) for k in EMPTY_UPDATE}


def _discardFiles(item):
    for f in item.get('files') or []:
        path = str(f.get('path') or '')
        try:
            os.remove(path)
        except OSError:
            pass
        try:
            os.rmdir(os.path.dirname(path))
        except OSError:
            pass


def _prune(items):
    """超上限先清已确认(广播=至少一台确认)的最旧条目, 仍超则清最旧。"""
    while len(items) > MAX_ITEMS:
        idx = next((n for n, i in enumerate(items) if i.get('ackedBy')), 0)
        _discardFiles(items.pop(idx))


# ---------------------------------------------------------------- 身份

def _sessionOrFull():
    """推送身份: 会话 Cookie 或全权令牌。返回 (agent|None, 错误应答|None);
    会话通过时 agent 为 None(审计记「会话」)。"""
    if auth.isAuthenticated():
        return None, None
    agent = agentFromRequest()
    if agent is None:
        return None, (jsonify({'error': 'unauthorized (需要会话或全权令牌)'}), 401)
    if not agentHasScope(agent, SCOPE_FULL):
        return None, (jsonify({'error': '令牌无此权限', 'need': SCOPE_FULL}), 403)
    return agent, None


def _fullOnly():
    """发布更新清单: 仅全权令牌(主管), 会话单独不放行。"""
    agent = agentFromRequest()
    if agent is not None and agentHasScope(agent, SCOPE_FULL):
        return agent, None
    if agent is None and not auth.isAuthenticated():
        return None, (jsonify({'error': 'unauthorized (需要全权令牌)'}), 401)
    return None, (jsonify({'error': '发布更新清单需要全权令牌',
                            'need': SCOPE_FULL}), 403)


def _deviceAgent():
    """拉取/确认身份: 必须是设备令牌(全权令牌也不能冒充设备拉取)。"""
    agent = agentFromRequest()
    if agent is None:
        return None, (jsonify({'error': 'unauthorized (需要设备令牌)'}), 401)
    if agent.get('kind') != 'device':
        return None, (jsonify({'error': '仅设备令牌可拉取/确认收件箱'}), 403)
    return agent, None


def _audit(action, target, result, detail, agent=None):
    kw = onBehalfOfKwargs(agent) if agent else {}
    events.log(action, target, result, detail, request.remote_addr, **kw)


# ---------------------------------------------------------------- 条目形状

def _publicItem(item):
    files = []
    for n, f in enumerate(item.get('files') or []):
        files.append({'name': f.get('name') or '', 'size': f.get('size') or 0,
                      'sha256': f.get('sha256') or '',
                      'downloadUrl': '/api/device/inbox/%s/download/%d'
                                     % (item['id'], n)})
    return {'id': item['id'], 'deviceId': item.get('deviceId') or '',
            'title': item.get('title') or '', 'body': item.get('body') or '',
            'shareId': item.get('shareId') or '',
            'createdAt': item.get('createdAt') or 0,
            'downloadUrl': files[0]['downloadUrl'] if files else None,
            'files': files}


def _visibleTo(item, deviceId):
    target = item.get('deviceId') or ''
    return not target or target == deviceId


def _text(raw, limit, field):
    text = str(raw or '').strip()
    if len(text) > limit:
        return None, (jsonify({'error': '%s 过长(上限 %d 字符)'
                                       % (field, limit)}), 400)
    return text, None


# ---------------------------------------------------------------- 推送

@blueprint.route('/api/device/inbox', methods=['POST'])
def deviceInboxPush():
    agent, err = _sessionOrFull()
    if err is not None:
        return err
    if request.is_json:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': '需要 JSON 请求体'}), 400
        uploads = []
    else:
        data = request.form
        uploads = [f for f in request.files.getlist('file')
                   if f is not None and (f.filename or '')]
    if len(uploads) > MAX_FILES:
        return jsonify({'error': '一次最多 %d 个文件' % MAX_FILES}), 400

    deviceId, err = _text(data.get('deviceId'), 64, 'deviceId')
    if err is not None:
        return err
    if deviceId and not any(str(d.get('id') or '') == deviceId
                            for d in device_auth.publicDevices()):
        return jsonify({'error': '设备不存在: %s(先配对再推送)' % deviceId}), 400
    title, err = _text(data.get('title'), MAX_TITLE, 'title')
    if err is not None:
        return err
    if not title and uploads:
        title = staging.safeAttachmentName(uploads[0].filename)
    if not title:
        return jsonify({'error': 'title 必填(带文件时缺省取文件名)'}), 400
    body, err = _text(data.get('body'), MAX_BODY, 'body')
    if err is not None:
        return err
    shareId, err = _text(data.get('shareId'), MAX_SHARE_ID, 'shareId')
    if err is not None:
        return err

    files = []
    for item in uploads:
        name = staging.safeAttachmentName(item.filename)
        if not name:
            _discardFiles({'files': files})
            return jsonify({'error': '文件名不合法(需纯文件名, ≤120 字符): %s'
                                     % (item.filename or '')}), 400
        try:
            # limitBytes=0 = 不限大小(推 APK/大文件不被上传上限卡住)
            path = staging.saveStagedStream(name, item.stream, 0,
                                            tasks_store.taskRoot())
            digest = hashlib.sha256()
            with open(path, 'rb') as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b''):
                    digest.update(chunk)
        except OSError as e:
            _discardFiles({'files': files})
            _audit('device.inbox.push', deviceId, 'fail', '写盘失败', agent)
            return jsonify({'error': '写盘失败: %s' % e}), 500
        files.append({'name': os.path.basename(path), 'path': path,
                      'size': os.path.getsize(path),
                      'sha256': digest.hexdigest()})

    entry = {'id': secrets.token_hex(8), 'deviceId': deviceId,
             'title': title, 'body': body, 'shareId': shareId,
             'files': files, 'createdAt': int(time.time()), 'ackedBy': {}}
    with _lock:
        items = _loadItems()
        items.append(entry)
        _prune(items)
        _saveItems(items)
    who = (agent or {}).get('name') or '会话'
    _audit('device.inbox.push', deviceId or 'broadcast', 'ok',
           '[%s] id=%s files=%d titleLen=%d'
           % (who, entry['id'], len(files), len(title)), agent)
    return jsonify({'ok': True, 'item': _publicItem(entry)})


# ---------------------------------------------------------------- 拉取/确认/下载

@blueprint.route('/api/device/inbox')
def deviceInboxPull():
    agent, err = _deviceAgent()
    if err is not None:
        return err
    deviceId = str(agent.get('id') or '')
    asked = (request.args.get('deviceId') or '').strip()
    if asked and asked != deviceId:
        return jsonify({'error': 'deviceId 与设备令牌不一致'}), 403
    with _lock:
        items = _loadItems()
    pending = [i for i in items if _visibleTo(i, deviceId)
               and deviceId not in (i.get('ackedBy') or {})]
    pending.sort(key=lambda i: i.get('createdAt') or 0)
    return jsonify({'deviceId': deviceId,
                    'items': [_publicItem(i) for i in pending]})


@blueprint.route('/api/device/inbox/<itemId>/ack', methods=['POST'])
def deviceInboxAck(itemId):
    agent, err = _deviceAgent()
    if err is not None:
        return err
    deviceId = str(agent.get('id') or '')
    with _lock:
        items = _loadItems()
        entry = next((i for i in items if i['id'] == itemId
                      and _visibleTo(i, deviceId)), None)
        if entry is None:
            return jsonify({'error': '条目不存在'}), 404
        ackedBy = entry.setdefault('ackedBy', {})
        if deviceId not in ackedBy:      # 幂等: 重复 ack 不改首次确认时间
            ackedBy[deviceId] = int(time.time())
            _saveItems(items)
        ackedAt = ackedBy[deviceId]
    _audit('device.inbox.ack', itemId, 'ok',
           'device=%s' % (agent.get('name') or deviceId), agent)
    return jsonify({'ok': True, 'id': itemId, 'ackedAt': ackedAt})


@blueprint.route('/api/device/inbox/<itemId>/download/<int:index>')
def deviceInboxDownload(itemId, index):
    agent = agentFromRequest()
    privileged = auth.isAuthenticated() or (
        agent is not None and agentHasScope(agent, SCOPE_FULL))
    isDevice = agent is not None and agent.get('kind') == 'device'
    if not privileged and not isDevice:
        if agent is not None:
            return jsonify({'error': '令牌无此权限', 'need': SCOPE_FULL}), 403
        return jsonify({'error': 'unauthorized (需要设备令牌)'}), 401
    with _lock:
        items = _loadItems()
    entry = next((i for i in items if i['id'] == itemId), None)
    if entry is None or (not privileged
                         and not _visibleTo(entry, str(agent.get('id') or ''))):
        return jsonify({'error': '条目不存在'}), 404
    files = entry.get('files') or []
    if index >= len(files):
        return jsonify({'error': '文件不存在'}), 404
    path = str(files[index].get('path') or '')
    # 纵深: 只发暂存区内的文件, 存储被改也不能借此读任意路径
    root = os.path.realpath(tasks_store.taskRoot())
    if not os.path.isfile(path) \
            or os.path.commonpath([root, os.path.realpath(path)]) != root:
        return jsonify({'error': '文件已不在暂存区'}), 404
    return send_file(path, as_attachment=True,
                     download_name=files[index].get('name') or 'download',
                     conditional=True)


# ---------------------------------------------------------------- APK 更新清单

@blueprint.route('/api/device/app-update')
def deviceAppUpdate():
    if not auth.isAuthenticated() and agentFromRequest() is None:
        return jsonify({'error': 'unauthorized (需要设备令牌)'}), 401
    with _lock:
        return jsonify(_loadUpdate())


@blueprint.route('/api/device/app-update', methods=['POST'])
def deviceAppUpdatePublish():
    agent, err = _fullOnly()
    if err is not None:
        return err
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '需要 JSON 请求体'}), 400
    versionName, err = _text(data.get('versionName'), 64, 'versionName')
    if err is not None:
        return err
    if not versionName:
        return jsonify({'error': 'versionName 必填'}), 400
    rawCode = data.get('versionCode')
    if isinstance(rawCode, bool) or not str(rawCode or '').strip().isdigit() \
            or int(rawCode) <= 0:
        return jsonify({'error': 'versionCode 必须是正整数'}), 400
    downloadUrl, err = _text(data.get('downloadUrl'), 2048, 'downloadUrl')
    if err is not None:
        return err
    parsed = urlparse(downloadUrl)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return jsonify({'error': 'downloadUrl 必须是 http(s) 地址'}), 400
    sha256 = str(data.get('sha256') or '').strip().lower()
    if len(sha256) != 64 or any(c not in '0123456789abcdef' for c in sha256):
        return jsonify({'error': 'sha256 必须是 64 位十六进制'}), 400
    notes, err = _text(data.get('notes'), MAX_BODY, 'notes')
    if err is not None:
        return err
    manifest = {'versionName': versionName, 'versionCode': int(rawCode),
                'downloadUrl': downloadUrl, 'sha256': sha256, 'notes': notes}
    with _lock:
        state.atomicWriteJson(config.statePath(APP_UPDATE_FILE), manifest)
    _audit('device.app_update.set', versionName, 'ok',
           '[%s] versionCode=%d' % (agent.get('name') or '',
                                    manifest['versionCode']), agent)
    return jsonify(manifest)
