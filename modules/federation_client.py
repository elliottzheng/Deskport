# -*- coding: utf-8 -*-
"""联邦 WS 成员面客户端: 主动出站连 Hub, 心跳/重连/对账, 指令本地复核。

成员不需要入站可见性。收到 Hub 指令先按本机共享范围声明复核
(check_command), 再分发给本地 handler; 未知 type 回 unsupported。
"""
import json
import random
import secrets
import threading
import time

import config
from modules import events, federation_crypto as fc
from modules.federation_ws import (HEARTBEAT_SEC, PROTOCOL_VERSION,
                                   hello_signed_bytes,
                                   RevocationStore, check_command,
                                   load_identity, normalize_scope,
                                   save_identity, verify_frame)

_CAPABILITY_OF = {'task.create': ('tasks', 'write'),
                  'task.prompt': ('tasks', 'write'),
                  'task.cancel': ('tasks', 'write'),
                  'task.call': ('tasks', 'write'),
                  'exec.run': ('exec', 'write'),
                  'file.list': ('files', 'read'),
                  'file.read': ('files', 'read'),
                  'file.write': ('files', 'write'),
                  'update.offer': ('update', 'read')}


def _health_report():
    """更新后健康自检回报: 当前 build + fed_apply 落盘状态 (done/rolled-back)。
    Hub 据此对账推送状态; 读不到也不拦握手。"""
    report = {'health': 'ok'}
    try:
        import modules.meta as meta
        report.update(meta.versionFields())
    except Exception:
        pass
    try:
        from modules import update_notes
        st = update_notes.readStatus()
        report['updateState'] = str(st.get('state') or '')
        report['message'] = str(st.get('message') or '')[:200]
    except Exception:
        pass
    return report


class FederationClient:
    def __init__(self, hub_base, member_id, name, scope=None, handlers=None,
                 connect=None, pinned_public=None):
        self.hub_base = hub_base.rstrip('/')
        self.member_id = member_id
        self.name = name
        self.scope = normalize_scope(scope)
        self.handlers = handlers or {}
        self._connect = connect          # callable(url) -> ws (send/recv/close)
        self.revocations = RevocationStore(
            config.statePath('federation-revocations-member.json'))
        self._stop = threading.Event()
        self._ws = None
        self._send_lock = threading.Lock()
        self._pinned = pinned_public
        self._seen_nonces = {}      # nonce -> expire (防重放)

    # ------------------------------------------------------------ 握手
    def hello_frame(self, challenge=''):
        ident = load_identity()
        payload = {'protocol': PROTOCOL_VERSION, 'memberId': self.member_id,
                   'name': self.name, 'challenge': challenge,
                   'ts': int(time.time()), 'scope': self.scope,
                   'report': _health_report()}
        payload['signature'] = fc.b64u(fc.sign(
            fc.b64u_decode(ident['seed']), hello_signed_bytes(payload)))
        return {'id': 'hello-' + secrets.token_hex(4), 'type': 'hello',
                'payload': payload}

    def _send(self, frame):
        with self._send_lock:
            self._ws.send(json.dumps(frame, ensure_ascii=False))

    def handle_frame(self, frame):
        """处理 Hub 下发帧; 先验 Hub 签名 (P0-1), 失败抛错断连。"""
        pinned = self._pinned or load_identity().get('pinnedHubPublic')
        ok, why = verify_frame(frame, pinned)
        if not ok:
            events.log('federation.ws', self.hub_base, 'deny',
                       '下行帧验签失败: %s' % why, '')
            raise ConnectionError('Hub 帧验签失败: %s' % why)
        now = time.time()
        self._seen_nonces = {n: e for n, e in self._seen_nonces.items()
                             if e > now}
        if frame['nonce'] in self._seen_nonces:
            raise ConnectionError('Hub 帧 nonce 重放')
        self._seen_nonces[frame['nonce']] = now + 600
        ftype = frame.get('type') or ''
        if ftype == 'welcome':
            rev = (frame.get('payload') or {}).get('revocations')
            if rev:
                self.revocations.apply(rev)
            return None
        if ftype == 'revoke.update':
            self.revocations.apply(frame.get('payload') or {})
            return None
        if ftype in ('pong', 'bye'):
            return None
        actor = frame.get('actor') or ''
        if not actor or self.revocations.is_revoked({'actor': actor}):
            return {'type': 'error', 'replyTo': frame.get('id'),
                    'payload': {'code': 403, 'error': 'actor 缺失或已被吊销'}}
        cap = _CAPABILITY_OF.get(ftype)
        if cap:
            need = cap[1]
            if ftype == 'task.call':
                # 按 method 分档 (Gemini P0-1): GET 只读镜像只需 tasks
                # read, POST (审批/续聊/取消等) 才要 write; method 缺省
                # 与成员 handler 同口径按 GET, 其余一律按写 fail-closed。
                method = str((frame.get('payload') or {}).get('method')
                             or 'GET').upper()
                need = 'read' if method == 'GET' else 'write'
            ok, why = check_command(self.scope, actor, cap[0], need)
            if not ok:
                events.log('federation.ws', actor, 'deny',
                           '%s %s' % (ftype, why), '')
                return {'type': 'error', 'replyTo': frame.get('id'),
                        'payload': {'code': 403, 'error': why}}
        handler = self.handlers.get(ftype)
        if handler is None:
            return {'type': 'error', 'replyTo': frame.get('id'),
                    'payload': {'code': 'unsupported', 'type': ftype}}
        try:
            result = handler(frame.get('payload') or {}, actor)
        except Exception as exc:  # noqa: BLE001 handler 崩不许断连
            events.log('federation.ws', actor, 'fail',
                       '%s handler 异常: %s' % (ftype, exc), '')
            return {'type': 'error', 'replyTo': frame.get('id'),
                    'payload': {'code': 500, 'error': '成员执行失败: %s' % exc}}
        return {'type': ftype + '.result', 'replyTo': frame.get('id'),
                'payload': result}

    # ------------------------------------------------------------ 主循环
    def run_forever(self):
        backoff = 1.0
        while not self._stop.is_set():
            started = time.time()
            try:
                self._session()
                if time.time() - started > 30:   # 稳定连接过才重置退避
                    backoff = 1.0
            except Exception as exc:  # noqa: BLE001 断线自愈
                events.log('federation.ws', self.hub_base, 'warn',
                           '连接中断: %s' % exc, '')
            delay = min(backoff, 60.0) * (0.5 + random.random())
            self._stop.wait(delay)
            backoff = min(backoff * 2, 60.0)

    def _session(self):
        connect = self._connect or _default_connect
        scheme = 'wss://' if self.hub_base.startswith('https://') else 'ws://'
        url = scheme + self.hub_base.split('://', 1)[1] + '/api/federation/ws'
        self._ws = connect(url)
        try:
            first = json.loads(self._ws.recv() or '{}')
            challenge = (first.get('payload') or {}).get('challenge') or ''
            self._send(self.hello_frame(challenge))
            threading.Thread(target=self._heartbeat, daemon=True).start()
            while not self._stop.is_set():
                raw = self._ws.recv()
                if raw is None:
                    break
                reply = self.handle_frame(json.loads(raw))
                if reply is not None:
                    self._send(reply)
        finally:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None

    def _heartbeat(self):
        while not self._stop.is_set() and self._ws is not None:
            self._stop.wait(HEARTBEAT_SEC)
            if self._ws is None:
                return
            try:
                self._send({'id': 'ping-' + secrets.token_hex(4),
                            'type': 'ping', 'payload': {}})
            except Exception:
                return

    def stop(self):
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass


class _SimpleWsAdapter:
    """simple-websocket (正式依赖) 适配 send/recv/close 接口。"""

    def __init__(self, url):
        from simple_websocket import Client
        self._ws = Client.connect(url, max_message_size=1048576)

    def send(self, text):
        self._ws.send(text)

    def recv(self):
        data = self._ws.receive()
        return data.decode('utf-8') if isinstance(data, bytes) else data

    def close(self):
        self._ws.close()


def _default_connect(url):
    return _SimpleWsAdapter(url)


def pin_hub_public(public_b64, member_id):
    """加入时钉扎 Hub 公钥与本机 memberId。"""
    ident = load_identity()
    ident['pinnedHubPublic'] = public_b64
    ident['memberId'] = member_id
    save_identity(ident)
