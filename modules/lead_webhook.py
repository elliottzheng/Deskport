# -*- coding: utf-8 -*-
"""外部主管 webhook 回调：收件箱新条目主动推送，免长轮询。

端点（智能体令牌通道，只管令牌绑定的自己主管）：
    POST   /api/agent/leads/webhook        注册/更新 {url, secret?, kinds?, includeText?}
    GET    /api/agent/leads/webhook        查看（secret 不回显）
    DELETE /api/agent/leads/webhook        注销
    POST   /api/agent/leads/webhook/test   发一条测试事件（同步等结果）

投递：leads_inbox.append 写 dir='up' 条目后异步触发。POST JSON
{id,event_id,eventId,event:'inbox',leadId,seq,kind,at[,text]}，头带
X-Deskport-Event-Id。event_id 幂等（"<leadId>:<seq>"，与 inbox/wait
长轮询同一 id，重试/重投恒定，消费方按它去重）；id 是单次投递 id。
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
import queue
import tempfile
import threading
import time
import urllib.parse
import uuid

from flask import Blueprint, g, jsonify, request

import config
from modules import agent_api, events, leads_store, state

log = logging.getLogger('lead_webhook')
blueprint = Blueprint('lead_webhook', __name__)

RETRY_DELAYS = (1, 5, 25)
TIMEOUT_SEC = 5
_LOCK = threading.RLock()
# daemon 工作线程 + 有界队列：ThreadPoolExecutor 非 daemon 线程会在
# 退出时 join，卡在 25s 重试退避里拖住进程关闭（Neon P2 实测项）。
_QUEUE = queue.Queue(maxsize=64)
_WORKERS = []
_PENDING = threading.BoundedSemaphore(64)   # 有界队列，满则丢弃（best-effort）
_CIRCUIT = {}                               # leadId -> [连败数, 熔断截止]
_CIRCUIT_FAILS, _CIRCUIT_SEC = 5, 300

def _path():
    return config.statePath('lead-webhooks.json')

def _load():
    with _LOCK:            # 与 _save 的 replace 串行，防 Windows 竞态丢投递
        try:
            with open(_path(), encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

def _save(data):
    """mkstemp+fchmod 0600 后 replace：secret 明文落盘无 0644 窗口。"""
    path = _path()
    parent = os.path.dirname(path) or '.'
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix='.tmp-wh-', suffix='.json')
    try:
        if hasattr(os, 'fchmod'):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        state.replaceWithRetry(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass

# 嵌入式翻译前缀：地址本身 is_global，但内嵌 IPv4 可指向内网/链路本地
# （实测 64:ff9b::a9fe:a9fe = NAT64 嵌 169.254.169.254 被放行）。
_EMBED_NETS = tuple(ipaddress.ip_network(n) for n in (
    '64:ff9b::/96', '64:ff9b:1::/48',   # NAT64 well-known / local-use
    '2001::/32',                        # Teredo
    '2002::/16',                        # 6to4
    '::ffff:0:0:0/96', '::/96'))          # SIIT / IPv4-compatible

def _ipBlocked(ip):
    if getattr(ip, 'ipv4_mapped', None) is not None:
        ip = ip.ipv4_mapped
    if ip.is_multicast or not ip.is_global:
        return True
    return any(ip in net for net in _EMBED_NETS)

def validateUrl(url):
    """返回 (parsed, error)。仅 https 公网主机。"""
    url = str(url or '').strip()
    if len(url) > 500:
        return None, 'url 太长'
    if any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return None, 'url 含控制字符/空白'
    p = urllib.parse.urlparse(url)
    if p.scheme != 'https':
        return None, '仅允许 https 回调'
    if not p.hostname or p.username or p.password or p.fragment:
        return None, 'url 不合法（需主机名、无 userinfo/fragment）'
    try:
        port = p.port
    except ValueError:
        return None, '端口不合法'
    if port is not None and port != 443:   # :0 显式端口也拒（曾放行）
        return None, '仅允许 443 端口'
    host = p.hostname.lower().rstrip('.')   # 尾点 localhost. 同样拦
    if host in ('localhost',) or host.endswith(('.local', '.internal')):
        return None, '禁止内网主机名'
    try:
        if _ipBlocked(ipaddress.ip_address(host)):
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
        if getattr(ip, 'ipv4_mapped', None) is not None:
            ip = ip.ipv4_mapped
        if _ipBlocked(ip):
            raise ValueError('解析到非公网地址')   # 不回显内网 IP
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
    try:
        conn.sock = ctx.wrap_socket(raw, server_hostname=parsed.hostname)
    except Exception:
        raw.close()          # TLS 失败不泄露 raw socket
        raise
    path = parsed.path or '/'
    if parsed.query:
        path += '?' + parsed.query
    headers = dict(headers)
    hostHdr = ('[%s]' % parsed.hostname if ':' in parsed.hostname
               else parsed.hostname)
    headers.update({'Host': hostHdr,
                    'Content-Type': 'application/json',
                    'Content-Length': str(len(body))})
    try:
        conn.request('POST', path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read(4096)
        return resp.status
    finally:
        conn.close()


def deliver(leadId, entry, hook=None, _post=None, _sleep=time.sleep,
            test=False):
    """投递一条（同步重试）；返回 (ok, detail)。测试可注入 _post。"""
    explicit = hook is not None
    hook = hook or _load().get(str(leadId))
    if not isinstance(hook, dict) or not hook.get('url'):
        return False, 'no webhook'
    if not explicit:
        lead = leads_store.get(str(leadId))
        if lead is None or (lead.get('status') or '') != 'active':
            with _LOCK:      # 主管退役/删除后残留 webhook 清理停推
                data = _load(); data.pop(str(leadId), None); _save(data)
            events.log('lead.webhook.cleanup', str(leadId), 'ok',
                       'lead inactive')
            return False, 'lead inactive'
    kinds = hook.get('kinds') or []
    # announce 是系统公告（部署预告）: 不受 kinds 过滤, 外部主管必须收到
    if not test and entry.get('kind') != 'announce' and kinds and entry.get('kind') not in kinds:
        return False, 'kind filtered'
    # test 事件 seq 恒 0：event_id 必须每次唯一，否则按 event_id 去重的
    # 消费方会把第二次 test 当重复丢掉（实测碰撞）。
    eventId = ('%s:test:%s' % (leadId, uuid.uuid4().hex) if test else
               str(entry.get('eventId')
                   or '%s:%s' % (leadId, entry.get('seq') or 0)))
    payload = {'id': uuid.uuid4().hex, 'event_id': eventId,
               'eventId': eventId, 'event': 'inbox',
               'leadId': str(leadId), 'seq': entry.get('seq'),
               'kind': entry.get('kind'), 'at': entry.get('at')}
    if hook.get('includeText'):
        payload['text'] = str(entry.get('text') or '')[:1000]
    body = json.dumps(payload, ensure_ascii=False).encode()
    parsed, err = validateUrl(hook['url'])
    if err:
        return False, err
    last = ''
    attempts = 1 if test else len(RETRY_DELAYS) + 1   # test 单次不阻塞
    for attempt in range(attempts):
        try:
            headers = {'X-Deskport-Event': 'inbox',
                       'X-Deskport-Event-Id': payload['event_id'],
                       'X-Deskport-Delivery': payload['id'],
                       'X-Deskport-Signature': sign(hook.get('secret'), body)}
            if _post is not None:
                status = _post(parsed, None, body, headers)
            else:
                status = _postOnce(parsed, _resolvePublic(parsed.hostname)[0],
                                   body, headers)
            if 200 <= status < 300:
                _CIRCUIT.pop(str(leadId), None)
                events.log('lead.webhook.deliver', str(leadId), 'ok',
                           'seq=%s attempt=%d' % (entry.get('seq'), attempt))
                return True, 'status %d' % status
            last = 'status %d' % status
            if 400 <= status < 500 and status != 429:
                break          # 客户端错误重试无意义
        except Exception as e:  # DNS/连接/TLS 全算投递失败，不抛
            last = '连接失败(%s)' % type(e).__name__   # 不回显内网 IP/细节
        if attempt < attempts - 1:
            _sleep(RETRY_DELAYS[attempt])
    fails, _until = _CIRCUIT.get(str(leadId), (0, 0))
    fails += 1
    _CIRCUIT[str(leadId)] = (fails, time.time() + _CIRCUIT_SEC
                             if fails >= _CIRCUIT_FAILS else 0)
    events.log('lead.webhook.deliver', str(leadId), 'fail',
               'seq=%s %s' % (entry.get('seq'), last))
    return False, last


def dispatch(leadId, entry):
    """append 钩子：有界线程池投递，绝不阻塞/影响落箱。

    best-effort：队列满/熔断期丢弃，以 inbox 游标为准（重启同样丢在飞）。
    """
    try:
        if str(leadId) not in _load():
            return
        fails, until = _CIRCUIT.get(str(leadId), (0, 0))
        if until and time.time() < until:
            # 丢弃必须进审计，不能只剩一行 log（消费方对账靠 events）
            events.log('lead.webhook.drop', str(leadId), 'fail',
                       'seq=%s circuit-open' % entry.get('seq'))
            return
        if not _PENDING.acquire(blocking=False):
            log.warning('webhook queue full, drop lead=%s', leadId)
            events.log('lead.webhook.drop', str(leadId), 'fail',
                       'seq=%s queue-full' % entry.get('seq'))
            return
        try:
            _ensureWorkers()
            _QUEUE.put_nowait((leadId, dict(entry)))
        except Exception:
            _PENDING.release()   # 入队失败必须还信号量，否则永久泄漏
            raise
    except Exception as e:
        log.warning('webhook dispatch failed: %s', e)


def _ensureWorkers():
    with _LOCK:
        while len(_WORKERS) < 4:
            t = threading.Thread(target=_worker, daemon=True,
                                 name='lead-webhook-%d' % len(_WORKERS))
            t.start()
            _WORKERS.append(t)


def _worker():
    while True:
        leadId, entry = _QUEUE.get()
        try:
            deliver(leadId, entry)
        except Exception as e:   # deliver 内部已兜，防线程被毒死
            log.warning('webhook worker failed: %s', e)
        finally:
            _PENDING.release()
            _QUEUE.task_done()


def _boundLead():
    """全权 + kind 白名单 + 主管 active，三重校验（Neon P0-1）。

    受限令牌（upload/share 带 lead）/联邦/设备/直连票据一律 403，
    防 includeText 外发收件箱；retired/paused 主管不可注册/测试。
    """
    agent, err = agent_api.requireAgentScope(agent_api.SCOPE_FULL)
    if err:
        return None, err
    if str(agent.get('kind') or '') not in ('', 'agent'):
        events.log('lead.webhook.deny', str(agent.get('name') or ''),
                   'deny', 'kind=%s' % agent.get('kind'), request.remote_addr)
        return None, (jsonify({'error': '只有智能体令牌能管理 webhook'}), 403)
    leadId = str(agent.get('lead') or getattr(g, 'agentLead', '') or '')
    lead = leads_store.get(leadId) if leadId else None
    if not isinstance(lead, dict):
        return None, (jsonify({'error': '当前令牌未绑定主管'}), 400)
    if (lead.get('status') or '') != 'active':
        return None, (jsonify({'error': '主管非 active 状态'}), 403)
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
        return jsonify({'error': '回调主机校验失败'}), 400   # 不回显解析 IP
    secret = str(body.get('secret') or '').strip()
    if body.get('secret') and (not secret or (not 16 <= len(secret) <= 256
                   or any(ord(c) <= 32 or ord(c) == 127 for c in secret))):
        return jsonify({'error': 'secret 须 16..256 字符且无空白/控制字符'}), 400
    kinds = body.get('kinds') or []
    if (not isinstance(kinds, list)
            or not all(isinstance(k, str) and 1 <= len(k.strip()) <= 64
                       for k in kinds)):
        return jsonify({'error': 'kinds 必须是字符串数组（单条 1..64）'}), 400
    kinds = list(dict.fromkeys(k.strip() for k in kinds))[:20]
    generated = not secret
    if generated:
        secret = 'whsec_' + secrets.token_urlsafe(32)
    hook = {'url': str(body['url']).strip(), 'secret': secret,
            'kinds': kinds, 'includeText': body.get('includeText') is True,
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
                         {'seq': 0, 'kind': 'webhook_test', 'at': time.time()},
                         test=True)   # 单次、绕 kinds，最长约 5 秒
    return jsonify({'ok': ok, 'detail': detail}), (200 if ok else 502)
