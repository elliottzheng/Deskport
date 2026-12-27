# -*- coding: utf-8 -*-
"""外部主管 webhook 回调：收件箱新条目主动推送，免长轮询。

端点（智能体令牌通道，只管令牌绑定的自己主管）：
    POST   /api/agent/leads/webhook        注册/更新 {url, secret?, kinds?, includeText?}
    GET    /api/agent/leads/webhook        查看（secret 不回显）
    DELETE /api/agent/leads/webhook        注销
    POST   /api/agent/leads/webhook/test   发一条测试事件（同步等结果）

投递：leads_inbox.append 写 dir='up' 条目后异步触发。POST JSON
{id,event:'inbox',leadId,seq,kind,at[,text]}，头带
X-Deskport-Signature: t=<unix>,v1=<HMAC-SHA256(secret, t+'.'+body)>，
接收方验签 + 时间窗防重放。includeText 缺省 False：只推 seq/kind，
正文自己拉 inbox，避免把内容散到第三方端点。

防 SSRF：仅 https、无 userinfo/fragment；注册与每次投递都解析 DNS，
任一解析结果是私网/回环/链路本地/保留/组播即拒绝；投递直连已校验
的 IP（SNI/证书校验仍用原主机名），堵 DNS rebinding 的解析-连接
窗口。不跟随重定向（3xx 视为失败）。重试 3 次退避 1/5/25 秒，
单次超时 5 秒。secret 服务端生成（或自带 ≥16 字符）只在注册响应
回显一次，落状态目录 lead-webhooks.json（HMAC 需明文，文件 0600）。
审计：注册/注销/投递成败进 events。
"""
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import secrets
import socket
import ssl
import threading
import time
import urllib.parse
import uuid

from flask import Blueprint, g, jsonify, request

import config
from modules import events, leads_store, state

log = logging.getLogger('lead_webhook')
blueprint = Blueprint('lead_webhook', __name__)

RETRY_DELAYS = (1, 5, 25)
TIMEOUT_SEC = 5
_LOCK = threading.Lock()


def _path():
    return config.statePath('lead-webhooks.json')


def _load():
    try:
        with open(_path(), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data):
    state.atomicWriteJson(_path(), data)
    try:
        os.chmod(_path(), 0o600)
    except OSError:
        pass


def validateUrl(url):
    """返回 (parsed, error)。仅 https 公网主机。"""
    url = str(url or '').strip()
    if len(url) > 500:
        return None, 'url 太长'
    p = urllib.parse.urlparse(url)
    if p.scheme != 'https':
        return None, '仅允许 https 回调'
    if not p.hostname or p.username or p.password or p.fragment:
        return None, 'url 不合法（需主机名、无 userinfo/fragment）'
    if p.port and p.port != 443:
        return None, '仅允许 443 端口'
    host = p.hostname.lower()
    if host in ('localhost',) or host.endswith(('.local', '.internal')):
        return None, '禁止内网主机名'
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return None, '禁止非公网 IP'
    except ValueError:
        pass
    return p, ''


def _resolvePublic(host):
    """解析并要求全部结果公网；返回 IP 列表或抛 ValueError。"""
    infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    ips = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError('解析到非公网地址 %s' % ip)
        if str(ip) not in ips:
            ips.append(str(ip))
    if not ips:
        raise ValueError('DNS 无结果')
    return ips


def sign(secret, body, ts=None):
    ts = int(ts if ts is not None else time.time())
    mac = hmac.new(str(secret).encode(), ('%d.' % ts).encode() + body,
                   hashlib.sha256).hexdigest()
    return 't=%d,v1=%s' % (ts, mac)


def _postOnce(parsed, ip, body, headers):
    ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(
        ip, 443, timeout=TIMEOUT_SEC, context=ctx)
    # 直连已校验 IP，SNI 与证书校验用原主机名（堵 rebinding）
    conn._context = ctx
    raw = socket.create_connection((ip, 443), timeout=TIMEOUT_SEC)
    conn.sock = ctx.wrap_socket(raw, server_hostname=parsed.hostname)
    path = parsed.path or '/'
    if parsed.query:
        path += '?' + parsed.query
    headers = dict(headers)
    headers.update({'Host': parsed.hostname,
                    'Content-Type': 'application/json',
                    'Content-Length': str(len(body))})
    try:
        conn.request('POST', path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read(4096)
        return resp.status
    finally:
        conn.close()


def deliver(leadId, entry, hook=None, _post=None, _sleep=time.sleep):
    """投递一条（同步重试）；返回 (ok, detail)。测试可注入 _post。"""
    hook = hook or _load().get(str(leadId))
    if not isinstance(hook, dict) or not hook.get('url'):
        return False, 'no webhook'
    kinds = hook.get('kinds') or []
    if kinds and entry.get('kind') not in kinds:
        return False, 'kind filtered'
    payload = {'id': uuid.uuid4().hex, 'event': 'inbox',
               'leadId': str(leadId), 'seq': entry.get('seq'),
               'kind': entry.get('kind'), 'at': entry.get('at')}
    if hook.get('includeText'):
        payload['text'] = str(entry.get('text') or '')[:1000]
    body = json.dumps(payload, ensure_ascii=False).encode()
    parsed, err = validateUrl(hook['url'])
    if err:
        return False, err
    last = ''
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            headers = {'X-Deskport-Event': 'inbox',
                       'X-Deskport-Delivery': payload['id'],
                       'X-Deskport-Signature': sign(hook.get('secret'), body)}
            if _post is not None:
                status = _post(parsed, None, body, headers)
            else:
                status = _postOnce(parsed, _resolvePublic(parsed.hostname)[0],
                                   body, headers)
            if 200 <= status < 300:
                events.log('lead.webhook.deliver', str(leadId), 'ok',
                           'seq=%s attempt=%d' % (entry.get('seq'), attempt))
                return True, 'status %d' % status
            last = 'status %d' % status
            if 400 <= status < 500 and status != 429:
                break          # 客户端错误重试无意义
        except Exception as e:  # DNS/连接/TLS 全算投递失败，不抛
            last = str(e)[:200]
        if attempt < len(RETRY_DELAYS):
            _sleep(RETRY_DELAYS[attempt])
    events.log('lead.webhook.deliver', str(leadId), 'fail',
               'seq=%s %s' % (entry.get('seq'), last))
    return False, last


def dispatch(leadId, entry):
    """append 钩子：有注册才起线程投递，绝不阻塞/影响落箱。"""
    try:
        if str(leadId) not in _load():
            return
        threading.Thread(target=deliver, args=(leadId, dict(entry)),
                         daemon=True, name='lead-webhook').start()
    except Exception as e:
        log.warning('webhook dispatch failed: %s', e)


def _boundLead():
    leadId = str(getattr(g, 'agentLead', '') or '')
    lead = leads_store.get(leadId) if leadId else None
    if not isinstance(lead, dict):
        return None, (jsonify({'error': '当前令牌未绑定主管'}), 400)
    return lead, None


@blueprint.route('/api/agent/leads/webhook', methods=['GET', 'POST', 'DELETE'])
def agentWebhook():
    lead, err = _boundLead()
    if err:
        return err
    leadId = str(lead['id'])
    if request.method == 'GET':
        hook = _load().get(leadId) or {}
        return jsonify({'webhook': {k: hook.get(k) for k in
                                    ('url', 'kinds', 'includeText', 'createdAt')}
                        if hook else None})
    if request.method == 'DELETE':
        with _LOCK:
            data = _load()
            existed = data.pop(leadId, None) is not None
            _save(data)
        events.log('lead.webhook.delete', leadId, 'ok' if existed else 'none')
        return jsonify({'ok': True, 'existed': existed})
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    parsed, verr = validateUrl(body.get('url'))
    if verr:
        return jsonify({'error': verr}), 400
    try:
        _resolvePublic(parsed.hostname)
    except Exception as e:
        return jsonify({'error': '回调主机校验失败: %s' % str(e)[:120]}), 400
    secret = str(body.get('secret') or '')
    if secret and len(secret) < 16:
        return jsonify({'error': 'secret 至少 16 字符'}), 400
    kinds = body.get('kinds') or []
    if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
        return jsonify({'error': 'kinds 必须是字符串数组'}), 400
    generated = not secret
    if generated:
        secret = 'whsec_' + secrets.token_urlsafe(32)
    hook = {'url': str(body['url']).strip(), 'secret': secret,
            'kinds': kinds[:20], 'includeText': body.get('includeText') is True,
            'createdAt': time.time()}
    with _LOCK:
        data = _load()
        data[leadId] = hook
        _save(data)
    events.log('lead.webhook.register', leadId, 'ok', parsed.hostname)
    out = {'ok': True, 'url': hook['url'], 'kinds': hook['kinds'],
           'includeText': hook['includeText']}
    if generated:
        out['secret'] = secret
        out['note'] = 'secret 只回显这一次，请保存用于验签'
    return jsonify(out)


@blueprint.route('/api/agent/leads/webhook/test', methods=['POST'])
def agentWebhookTest():
    lead, err = _boundLead()
    if err:
        return err
    ok, detail = deliver(str(lead['id']),
                         {'seq': 0, 'kind': 'webhook_test', 'at': time.time()})
    return jsonify({'ok': ok, 'detail': detail}), (200 if ok else 502)
