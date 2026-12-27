# -*- coding: utf-8 -*-
"""联邦 WS Hub 面: 成员连接注册表 + WS 端点接线 (从 federation_ws 拆出,
结构预算 400 行)。授权/票据/身份在 federation_ws。"""
import json
import secrets
import threading
import time

import config
from modules import events
from modules.federation import crypto as fc, report as federation_report
from modules.federation.challenge import ChallengePool
from modules.federation.queue import OfflineQueue
from modules.federation.ws_lease import LeaseTracker
from modules.federation.ws import (DEFAULT_SCOPE, HEARTBEAT_SEC, OFFLINE_AFTER_SEC,
                                   issue_direct_ticket,
                                   PROTOCOL_VERSION,
                                   QUEUE_TTL_SEC, check_command,
                                   hello_signed_bytes, hub_revocations, intersect_scope,
                                   normalize_scope, sign_frame)

class MemberConnection:
    def __init__(self, member_id, name, scope, send):
        self.member_id = member_id
        self.name = name
        self.scope = scope
        self.send = send            # callable(frame_dict)
        self.last_seen = time.time()
        self.report = {}            # nodes/apps/sessions 上报缓存
        self.pending = {}           # req id -> (event, result)
        self.queue = []             # 离线排队指令 [(expire, frame)]
        self.closed = False         # 被踢/被顶替后帧不再处理
        self.close = None           # WS 层注入的 close()，踢人时真断 socket
        self.lease_id = ''; self.instance_id = ''; self.lease_meta = {}


class HubRegistry:
    """成员连接注册表 + 信封分发。send 由 WS 层注入, 核心可单测。"""

    def __init__(self, members_public, queue=None):
        """members_public: callable(member_id) -> public bytes | None
        (Hub 登记的成员公钥; None = 未登记/已吊销)。
        queue: OfflineQueue (缺省 stateDir 落盘, 测试可注入 tmp)。"""
        self._queue = queue or OfflineQueue()
        self._members_public = members_public
        self._lock = threading.RLock()   # call 复核内转 _offline_call 需重入
        self.connections = {}
        self.handlers = {}          # type -> callable(member, frame) -> payload
        self.on_connect = []        # callable(conn, report) hello 后触发 (补推等)
        self._challenges = ChallengePool()  # 一次性+按IP限速+LRU (P2-2)
        self._leases = LeaseTracker()

    def issue_challenge(self, ip=''):
        """签发一次性 challenge; ip 超限 (未用数/速率) 返回 ''。"""
        with self._lock:
            return self._challenges.issue(ip)

    def handle_hello(self, frame, send):
        payload = frame.get('payload') or {}
        member_id = str(payload.get('memberId') or '')
        public = self._members_public(member_id)
        if public is None:
            return None, '成员未登记或已吊销'
        challenge = str(payload.get('challenge') or '')
        with self._lock:
            valid = self._challenges.take(challenge)
        if not valid:
            return None, 'challenge 无效或已过期 (防重放)'
        signed = hello_signed_bytes(payload)
        try:
            sig = fc.b64u_decode(str(payload.get('signature') or ''))
        except (ValueError, TypeError):
            return None, '签名格式错误'
        if not fc.verify(public, signed, sig):
            return None, '成员签名验签失败'
        try:
            ts = float(payload.get('ts') or 0)
        except (TypeError, ValueError):
            return None, 'ts 格式错误'
        if abs(time.time() - ts) > fc.CLOCK_SKEW_SEC:
            return None, '时钟偏移过大'
        conn = MemberConnection(member_id, str(payload.get('name') or member_id),
                                normalize_scope(payload.get('scope')), send)
        self._queue.remember_scope(member_id, conn.scope)
        conn.queue = self._queue.items(member_id)
        conn.instance_id = str(payload.get('instanceId') or '')[:64]
        with self._lock:
            old = self.connections.get(member_id)
            conn.lease_id, rep = self._leases.register(member_id, conn.instance_id, old)
            conn.lease_meta = self._leases.info(member_id)
            self.connections[member_id] = conn
        if old is not None:
            reason = (rep or {}).get('reason') or 'replaced'
            retry_sec = (rep or {}).get('retryAfterSec') or 5.0
            events.log('federation.ws', member_id, 'warn',
                       '新连接顶替旧连接 reason=%s prev=%s new=%s retryAfter=%.1fs'
                       % (reason, (rep or {}).get('prevLeaseId', ''), conn.lease_id, retry_sec), '')
            self._kick(old, 'replaced', code=502, extra={'replaceReason': reason, 'retryAfterSec': retry_sec})
        welcome = {'type': 'welcome', 'replyTo': frame.get('id'),
                   'payload': {'protocol': PROTOCOL_VERSION, 'heartbeatSec': HEARTBEAT_SEC,
                               'hubTime': int(time.time()), 'leaseId': conn.lease_id,
                               'revocations': hub_revocations().snapshot()}}
        send(sign_frame(welcome))
        self._flush_queue(conn)
        report = payload.get('report') if isinstance(
            payload.get('report'), dict) else {}
        # 观测部分清洗封顶后缓存 (旧成员不发 summary/nodes 则为空)
        cleaned = federation_report.clean_report(report)
        conn.report['hello'] = dict(report, **cleaned)
        for callback in list(self.on_connect):
            try:
                callback(conn, report)
            except Exception:   # 钩子失败不许断连接 (补推/对账)
                events.log('federation.ws', member_id, 'warn',
                           'on_connect 钩子异常', '')
        return conn, ''

    def _fail_pending(self, conn, code):
        """标记连接关闭并唤醒全部等待中的 call (P0-4): 否则调用方要
        等满超时 (update.offer 330s)。closed 与 pending 摘除在锁内
        原子完成, 与 call 注册 pending 的复核互斥, 不漏唤醒。"""
        with self._lock:
            conn.closed = True
            conn.last_seen = 0
            pending = list(conn.pending.values())
            conn.pending = {}
        for event, box in pending:
            box.append({'payload': {'error': '成员连接已断开',
                                    'code': code}})
            event.set()

    def connection_lost(self, conn):
        """自然断连 (socket 关闭/异常): 唤醒 pending, 但保留连接对象
        作离线队列持有者 (task.create 排队等重连 hello 转移队列)。"""
        self._fail_pending(conn, 502)

    def _kick(self, conn, reason, code=403, clear_queue=False, extra=None):
        """断开成员连接并发送 bye（顶替带 replaceReason/retryAfterSec）。"""
        self._fail_pending(conn, code)
        if clear_queue: conn.queue = []; self._queue.clear(conn.member_id)
        bye_payload = dict(extra or {}, reason=reason)
        try:
            conn.send(sign_frame({'type': 'bye', 'payload': bye_payload}))
        except Exception:
            pass
        if conn.close is not None:
            try:
                conn.close()
            except Exception:
                pass

    def disconnect(self, member_id, reason='removed'):
        """删成员时踢掉其 WS 连接；返回是否确有连接被踢。"""
        with self._lock:
            conn = self.connections.pop(member_id, None)
        if conn is None:
            self._queue.clear(member_id)   # 无活连接也清落盘队列
            return False
        self._kick(conn, reason, clear_queue=True)
        events.log('federation.ws', member_id, 'warn',
                   '成员连接已被踢 (%s)' % reason, '')
        return True

    def handle_frame(self, conn, frame):
        if not isinstance(frame, dict) or conn.closed:
            return
        conn.last_seen = time.time()
        ftype = frame.get('type') or ''
        if ftype == 'ping':
            conn.send(sign_frame({'type': 'pong', 'replyTo': frame.get('id'),
                       'payload': {'hubTime': int(time.time())}}))
        elif ftype in ('nodes.report', 'apps.report', 'sessions.report',
                       'scope.update'):
            if ftype == 'scope.update':
                conn.scope = intersect_scope(conn.scope,
                                             normalize_scope(frame.get('payload')))
                self._queue.remember_scope(conn.member_id, conn.scope)
            else:
                conn.report[ftype] = federation_report.clean_report(
                    frame.get('payload')) if ftype == 'nodes.report' \
                    else frame.get('payload')
        elif frame.get('replyTo') in conn.pending or any(
                f.get('id') == frame.get('replyTo') for _e, f in conn.queue):
            # 先查在线 pending (热路径不碰离线队列落盘, 二次复审#3);
            # replyTo 在 conn.queue 镜像里才 ack 出队 (两者可同时命中)
            if any(f.get('id') == frame.get('replyTo')
                   for _e, f in conn.queue):
                self._queue.ack(conn.member_id, frame.get('replyTo'))
            conn.queue = [(e, f) for e, f in conn.queue
                          if f.get('id') != frame.get('replyTo')]
            hit = conn.pending.pop(frame.get('replyTo'), None)
            if hit is not None:
                hit[1].append(frame)
                hit[0].set()
        elif ftype in self.handlers:
            result = self.handlers[ftype](conn, frame)
            if result is not None:
                conn.send(sign_frame({'type': ftype + '.result',
                           'replyTo': frame.get('id'), 'payload': result}))
        else:
            conn.send(sign_frame({'type': 'error', 'replyTo': frame.get('id'),
                       'payload': {'code': 'unsupported', 'type': ftype}}))

    def call(self, member_id, ftype, payload, actor, capability=None,
             need='read', timeout=30):
        """Hub 向成员下发指令并等响应; 离线时任务创建类排队 (TTL)。"""
        with self._lock:
            conn = self.connections.get(member_id)
        frame = {'id': 'req-' + secrets.token_hex(6), 'type': ftype,
                 'ts': int(time.time()), 'actor': actor, 'payload': payload}
        if capability is None and ftype == 'task.create':
            capability, need = 'tasks', 'write'   # 离线入队鉴权同口径
        if conn is None or conn.closed \
                or time.time() - conn.last_seen > OFFLINE_AFTER_SEC:
            return self._offline_call(member_id, conn, ftype, frame,
                                      actor, capability, need)
        if capability:
            ok, why = check_command(conn.scope, actor, capability, need)
            if not ok:
                return {'error': why, 'code': 403}
        event = threading.Event()
        box = []
        with self._lock:
            # 注册 pending 与断连标记互斥复核 (P0-4): 复核不过说明
            # 连接刚断/被顶替, pending 挂上去没人唤醒, 转离线路径
            if conn.closed or self.connections.get(member_id) is not conn:
                return self._offline_call(member_id, conn, ftype, frame,
                                          actor, capability, need)
            if len(conn.pending) >= 100:
                return {'error': '成员待响应指令过多', 'code': 429}
            conn.pending[frame['id']] = (event, box)
        try:
            conn.send(sign_frame(frame))
        except Exception:   # send 失败清理 pending (审计 P1-7)
            conn.pending.pop(frame['id'], None)
            return {'error': '成员连接已断开', 'code': 502}
        if not event.wait(timeout):
            conn.pending.pop(frame['id'], None)
            return {'error': '成员响应超时'}
        return box[0].get('payload') or {}

    def _offline_call(self, member_id, conn, ftype, frame, actor='',
                      capability=None, need='write'):
        """离线路径: 仅 task.create 排队 (TTL, 落盘等 ACK), 其余报离线。
        入队前鉴权 (Gemini P1-2): 只允许已登记 member_id, 且按成员
        最近 hello scope (无记录用缺省声明) check_command 封顶;
        未登记不建幽灵连接/队列。连接刚被顶替时报 502 让调用方重试。"""
        if ftype != 'task.create':
            return {'error': '成员离线'}
        if self._members_public(member_id) is None:
            return {'error': '成员未登记或已吊销', 'code': 403}
        with self._lock:
            cur = self.connections.get(member_id)
            if cur is not None and cur is not conn and not cur.closed \
                    and time.time() - cur.last_seen <= OFFLINE_AFTER_SEC:
                return {'error': '成员连接已切换，请重试', 'code': 502}
        scope = conn.scope if conn is not None else \
            self._queue.scope_for(member_id) or DEFAULT_SCOPE
        ok, why = check_command(scope, actor, capability or 'tasks', need)
        if not ok:
            return {'error': why, 'code': 403}
        expire = time.time() + QUEUE_TTL_SEC
        if not self._queue.enqueue(member_id, expire, frame, scope=scope):
            return {'error': '离线队列已满', 'code': 429}
        if cur is not None:
            cur.queue = self._queue.items(member_id)
        return {'queued': True, 'id': frame['id']}

    def _flush_queue(self, conn):
        """下发落盘离线指令但不清除: 等成员 result 帧 ACK 才出队,
        断连未 ACK 的下次 hello 重发 (at-least-once)。"""
        conn.queue = self._queue.items(conn.member_id)
        for _expire, frame in list(conn.queue):
            conn.send(sign_frame(frame))

    def purge_queued_actor(self, actor):
        """令牌吊销: 清落盘队列中该 actor 指令 + 各连接内存镜像。"""
        self._queue.purge_actor(actor)
        with self._lock:
            conns = list(self.connections.values())
        for conn in conns:
            conn.queue = [(e, f) for e, f in conn.queue
                          if f.get('actor') != actor]

    def broadcast_revocation(self):
        snap = hub_revocations().snapshot()
        with self._lock:
            conns = list(self.connections.values())
        for conn in conns:
            try:
                conn.send(sign_frame({'type': 'revoke.update', 'payload': snap}))
            except Exception:
                pass


# ---------------------------------------------------------------- WS 端点接线
_registry = None
_registry_lock = threading.Lock()


def _members_public(member_id):
    """Hub 登记的成员公钥: remotes[] 条目 publicKey (b64u)。"""
    for remote in config.getRemotes():
        if remote.get('id') == member_id and remote.get('publicKey'):
            try:
                return fc.b64u_decode(str(remote['publicKey']))
            except (ValueError, TypeError):
                return None
    return None


def registry():
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = HubRegistry(_members_public)
        return _registry


def ws_status():
    return federation_report.ws_status_rows(registry().connections.values())


def register(app, sock):
    """挂载 /api/federation/ws: 先下发一次性 challenge, 成员回 hello 验签,
    之后信封帧双向多路复用。鉴权全在 hello 签名, 无 Cookie/token。"""
    if sock is None:
        return

    def ws_federation(ws):
        reg = registry()
        conn = None
        send_lock = threading.Lock()

        def send(frame):
            with send_lock:
                ws.send(json.dumps(frame, ensure_ascii=False))

        try:
            from flask import request as _req
            from modules.client_ip import clientIp
            challenge = reg.issue_challenge(clientIp(_req))
            if not challenge:      # challenge 池满: 立即断连 (P1-7)
                send({'type': 'error', 'payload': {'error': 'handshake failed'}})
                return
            send({'type': 'challenge',
                  'payload': {'challenge': challenge,
                              'protocol': PROTOCOL_VERSION}})
            raw = ws.receive(timeout=30)
            if not raw:
                return
            frame = json.loads(raw)
            if frame.get('type') != 'hello':
                send({'type': 'error', 'payload': {'error': '首帧须为 hello'}})
                return
            conn, why = reg.handle_hello(frame, send)
            if conn is None:
                events.log('federation.ws', '', 'deny', why, '')
                send({'type': 'error', 'payload': {'error': 'handshake failed'}})
                return
            conn.close = getattr(ws, 'close', None)
            events.log('federation.ws', conn.member_id, 'ok', '成员 WS 已连接', '')
            while not conn.closed:
                raw = ws.receive()
                if raw is None:
                    break
                try:
                    reg.handle_frame(conn, json.loads(raw))
                except (ValueError, TypeError):
                    send({'type': 'error', 'payload': {'error': '帧不是合法 JSON'}})
        except Exception as exc:  # noqa: BLE001 连接层异常只记日志
            events.log('federation.ws', '', 'warn', 'WS 连接结束: %s' % exc, '')
        finally:
            if conn is not None:
                # 断连/顶替/被踢都唤醒 pending (P0-4), 不等调用方超时;
                # 顶替时 conn 是旧连接, 不影响注册表里的新连接
                reg.connection_lost(conn)

    sock.route('/api/federation/ws')(ws_federation)

    def direct_ticket():
        from flask import jsonify, request
        from modules.agent_api import requireAgentScope
        agent, err = requireAgentScope()
        if agent is None:
            return err
        data = request.get_json(silent=True) or {}
        member = str(data.get('member') or '').strip()
        if not member:
            return jsonify({'error': 'member 必填（票据须绑定成员）'}), 400
        actor = 'agent-token:%s' % (agent.get('name') or agent.get('id') or '')
        ticket, claims = issue_direct_ticket(
            actor, tier=str(data.get('tier') or 'full-scope'), member=member)
        return jsonify({'ticket': ticket, 'claims': claims})

    app.add_url_rule('/api/agent/federation/direct-ticket',
                     'agent-federation-direct-ticket', direct_ticket,
                     methods=['POST'])
