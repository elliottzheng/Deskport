# -*- coding: utf-8 -*-
"""联邦 WS 反向通道 (Hub 面) + 授权判定 + 直连票据。

设计见 docs/federation-ws.md。成员主动出站连 Hub /api/federation/ws,
hello 帧带 Ed25519 签名与共享范围声明; Hub 验签后经同一连接下发指令,
信封 {id,type,replyTo,ts,actor,payload} 多路复用。旧拉取成员不受影响
(remotes[].transport 缺省 pull, ws 成员 base 可空)。
"""
import json
import os
import secrets
import threading
import time

import config
from modules import events, federation_crypto as fc

PROTOCOL_VERSION = 1
HEARTBEAT_SEC = 20
OFFLINE_AFTER_SEC = 60
QUEUE_TTL_SEC = 600                 # 离线任务创建排队 TTL (拍板 10 分钟)

DEFAULT_SCOPE = {
    'nodes': ['local'],
    'capabilities': {'tasks': 'write', 'exec': 'none', 'files': 'none',
                     'terminal': False, 'apps': [], 'update': True},
    'actors': {'hub-owner': 'full-scope', 'lead:*': 'full-scope',
               'agent-token:*': 'full-scope'},
}
_LEVELS = {'none': 0, 'read': 1, 'write': 2, 'full-scope': 3}


def normalize_scope(raw):
    """成员声明归一: 缺省保守 (tasks write 其余关), actor 缺省同 Hub 级。"""
    scope = json.loads(json.dumps(DEFAULT_SCOPE))
    if isinstance(raw, dict):
        if isinstance(raw.get('nodes'), list) and raw['nodes']:
            scope['nodes'] = [str(n)[:40] for n in raw['nodes'][:20]]
        caps = raw.get('capabilities')
        if isinstance(caps, dict):
            for key in ('tasks', 'exec', 'files'):
                if caps.get(key) in _LEVELS:
                    scope['capabilities'][key] = caps[key]
            for key in ('terminal', 'update'):
                if isinstance(caps.get(key), bool):
                    scope['capabilities'][key] = caps[key]
            if isinstance(caps.get('apps'), list):
                scope['capabilities']['apps'] = [str(a)[:40]
                                                 for a in caps['apps'][:50]]
        actors = raw.get('actors')
        if isinstance(actors, dict):
            for name, tier in actors.items():
                if tier in _LEVELS or tier == 'deny':
                    scope['actors'][str(name)[:60]] = tier
    return scope


def actor_tier(scope, actor):
    actors = (scope or {}).get('actors') or {}
    if actor in actors:
        return actors[actor]
    prefix = str(actor).split(':', 1)[0] + ':*'
    return actors.get(prefix, 'full-scope')


def check_command(scope, actor, capability, need='read'):
    """三方交集的成员侧封顶: 能力声明 ∩ actor 档。返回 (ok, why)。"""
    caps = (scope or {}).get('capabilities') or {}
    have = caps.get(capability)
    if isinstance(have, bool):
        if not have:
            return False, '成员未共享 %s' % capability
    elif _LEVELS.get(have, 0) < _LEVELS.get(need, 1):
        return False, '成员 %s 仅 %s, 需要 %s' % (capability, have, need)
    tier = actor_tier(scope, actor)
    if tier == 'deny':
        return False, '成员拒绝 actor %s' % actor
    if tier != 'full-scope' and _LEVELS.get(tier, 0) < _LEVELS.get(need, 1):
        return False, 'actor %s 档位 %s 不足' % (actor, tier)
    return True, ''


# ---------------------------------------------------------------- 身份与密钥

def _identity_path():
    return config.statePath('federation-identity.json')


def load_identity():
    """本机联邦身份: {seed, public, hubId, pinnedHubPublic, memberId}。
    seed 是私钥材料, 只存 stateDir 受限文件, 不进 config/更新包。"""
    try:
        with open(_identity_path(), encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get('seed'):
            return data
    except (OSError, ValueError):
        pass
    seed, public = fc.generate_keypair()
    data = {'seed': fc.b64u(seed), 'public': fc.b64u(public),
            'hubId': 'hub-' + secrets.token_hex(4)}
    save_identity(data)
    return data


def save_identity(data):
    os.makedirs(config.stateDir(), exist_ok=True)
    tmp = _identity_path() + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, _identity_path())


def hub_signing_seed():
    return fc.b64u_decode(load_identity()['seed'])


def hub_public():
    return fc.b64u_decode(load_identity()['public'])


# ---------------------------------------------------------------- 吊销名单

class RevocationStore:
    """Hub 吊销名单: actor/jti 集合 + 版本号, 经 WS 下发成员落盘。"""

    def __init__(self, path=None):
        self._path = path
        self._lock = threading.Lock()
        self.version = 0
        self.actors = set()
        self.jtis = set()
        if path:
            try:
                with open(path, encoding='utf-8') as f:
                    data = json.load(f)
                self.version = int(data.get('version') or 0)
                self.actors = set(data.get('actors') or [])
                self.jtis = set(data.get('jtis') or [])
            except (OSError, ValueError):
                pass

    def revoke(self, actor=None, jti=None):
        with self._lock:
            if actor:
                self.actors.add(actor)
            if jti:
                self.jtis.add(jti)
            self.version += 1
            self._save()
            return self.snapshot()

    def apply(self, snapshot):
        """成员侧应用 Hub 下发: 只接受更新版本。"""
        with self._lock:
            if int(snapshot.get('version') or 0) <= self.version:
                return False
            self.version = int(snapshot['version'])
            self.actors = set(snapshot.get('actors') or [])
            self.jtis = set(snapshot.get('jtis') or [])
            self._save()
            return True

    def is_revoked(self, claims):
        return (claims.get('actor') in self.actors
                or claims.get('jti') in self.jtis)

    def snapshot(self):
        return {'version': self.version, 'actors': sorted(self.actors),
                'jtis': sorted(self.jtis)}

    def _save(self):
        if not self._path:
            return
        tmp = self._path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.snapshot(), f)
        os.replace(tmp, self._path)


_hub_revocations = None


def hub_revocations():
    global _hub_revocations
    if _hub_revocations is None:
        _hub_revocations = RevocationStore(
            config.statePath('federation-revocations.json'))
    return _hub_revocations


# ---------------------------------------------------------------- 直连票据

def issue_direct_ticket(actor, tier='full-scope', member=None):
    """外部主管凭 Hub Agent Token 换 1 天直连票据 (成员验 Hub 签名)。"""
    ident = load_identity()
    ticket, claims = fc.issue_ticket(hub_signing_seed(), {
        'iss': ident['hubId'], 'actor': actor, 'tier': tier,
        'member': member or ''})
    events.log('federation.ticket', actor, 'ok',
               'member=%s jti=%s' % (member or '*', claims['jti']), '')
    return ticket, claims


_TIER_RANK = {'deny': 0, 'read': 1, 'read-only': 1, 'write': 2, 'full-scope': 3}


def verify_direct_ticket(ticket, pinned_hub_public, scope, revocations,
                         member_id=None):
    """成员侧验直连票据: 验签+吊销+绑定成员+档位封顶 (审计 P1)。
    有效档 = min(票据 tier, 成员对该 actor 的档), 写 claims['effectiveTier']。"""
    claims = fc.verify_ticket(pinned_hub_public, ticket)
    if claims is None:
        return None, '票据验签失败或已过期'
    bound = claims.get('member') or ''
    if bound and member_id and bound != member_id:
        return None, '票据绑定其他成员, 不可在此使用'
    if revocations is not None and revocations.is_revoked(claims):
        return None, '票据已被吊销'
    member_tier = actor_tier(scope, claims.get('actor') or '')
    ticket_tier = claims.get('tier') if claims.get('tier') in _TIER_RANK else 'read'
    effective = min((member_tier, ticket_tier), key=lambda t: _TIER_RANK[t])
    if effective == 'deny':
        return None, '成员拒绝该 actor 直连'
    claims['effectiveTier'] = effective
    return claims, ''


# ---------------------------------------------------------------- Hub 注册表

def hello_signed_bytes(payload):
    """hello 全字段签名材料: challenge/memberId/name/ts/scope 全部覆盖,
    防截获帧改 ts/scope 重放 (审计 P0)。"""
    body = {k: payload.get(k) for k in
            ('challenge', 'memberId', 'name', 'ts', 'scope', 'protocol')}
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')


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


class HubRegistry:
    """成员连接注册表 + 信封分发。send 由 WS 层注入, 核心可单测。"""

    def __init__(self, members_public):
        """members_public: callable(member_id) -> public bytes | None
        (Hub 登记的成员公钥; None = 未登记/已吊销)。"""
        self._members_public = members_public
        self._lock = threading.Lock()
        self.connections = {}
        self.handlers = {}          # type -> callable(member, frame) -> payload
        self._challenges = {}       # challenge -> expire (一次性, 防重放)

    def issue_challenge(self):
        challenge = secrets.token_hex(16)
        with self._lock:
            now = time.time()
            self._challenges = {c: e for c, e in self._challenges.items()
                                if e > now}
            self._challenges[challenge] = now + 60
        return challenge

    def handle_hello(self, frame, send):
        payload = frame.get('payload') or {}
        member_id = str(payload.get('memberId') or '')
        public = self._members_public(member_id)
        if public is None:
            return None, '成员未登记或已吊销'
        challenge = str(payload.get('challenge') or '')
        with self._lock:
            expire = self._challenges.pop(challenge, None)
        if not expire or expire < time.time():
            return None, 'challenge 无效或已过期 (防重放)'
        signed = hello_signed_bytes(payload)
        try:
            sig = fc.b64u_decode(str(payload.get('signature') or ''))
        except (ValueError, TypeError):
            return None, '签名格式错误'
        if not fc.verify(public, signed, sig):
            return None, '成员签名验签失败'
        if abs(time.time() - float(payload.get('ts') or 0)) > fc.CLOCK_SKEW_SEC:
            return None, '时钟偏移过大'
        conn = MemberConnection(member_id, str(payload.get('name') or member_id),
                                normalize_scope(payload.get('scope')), send)
        with self._lock:
            old = self.connections.get(member_id)
            if old is not None:
                conn.queue = old.queue
            self.connections[member_id] = conn
        if old is not None:
            events.log('federation.ws', member_id, 'warn',
                       '新连接顶替旧连接', '')
            try:
                old.send({'type': 'bye', 'payload': {'reason': 'replaced'}})
            except Exception:
                pass
        welcome = {'type': 'welcome', 'replyTo': frame.get('id'),
                   'payload': {'protocol': PROTOCOL_VERSION,
                               'heartbeatSec': HEARTBEAT_SEC,
                               'hubTime': int(time.time()),
                               'revocations': hub_revocations().snapshot()}}
        send(welcome)
        self._flush_queue(conn)
        return conn, ''

    def handle_frame(self, conn, frame):
        conn.last_seen = time.time()
        ftype = frame.get('type') or ''
        if ftype == 'ping':
            conn.send({'type': 'pong', 'replyTo': frame.get('id'),
                       'payload': {'hubTime': int(time.time())}})
        elif ftype in ('nodes.report', 'apps.report', 'sessions.report',
                       'scope.update'):
            if ftype == 'scope.update':
                conn.scope = normalize_scope(frame.get('payload'))
            else:
                conn.report[ftype] = frame.get('payload')
        elif frame.get('replyTo') in conn.pending:
            event, box = conn.pending.pop(frame['replyTo'])
            box.append(frame)
            event.set()
        elif ftype in self.handlers:
            result = self.handlers[ftype](conn, frame)
            if result is not None:
                conn.send({'type': ftype + '.result',
                           'replyTo': frame.get('id'), 'payload': result})
        else:
            conn.send({'type': 'error', 'replyTo': frame.get('id'),
                       'payload': {'code': 'unsupported', 'type': ftype}})

    def call(self, member_id, ftype, payload, actor, capability=None,
             need='read', timeout=30):
        """Hub 向成员下发指令并等响应; 离线时任务创建类排队 (TTL)。"""
        with self._lock:
            conn = self.connections.get(member_id)
        frame = {'id': 'req-' + secrets.token_hex(6), 'type': ftype,
                 'ts': int(time.time()), 'actor': actor, 'payload': payload}
        if conn is None or time.time() - conn.last_seen > OFFLINE_AFTER_SEC:
            if ftype == 'task.create':
                queue_conn = conn or MemberConnection(member_id, member_id,
                                                      DEFAULT_SCOPE, lambda f: None)
                queue_conn.last_seen = 0
                queue_conn.queue.append((time.time() + QUEUE_TTL_SEC, frame))
                with self._lock:
                    self.connections.setdefault(member_id, queue_conn)
                return {'queued': True, 'id': frame['id']}
            return {'error': '成员离线'}
        if capability:
            ok, why = check_command(conn.scope, actor, capability, need)
            if not ok:
                return {'error': why, 'code': 403}
        event = threading.Event()
        box = []
        conn.pending[frame['id']] = (event, box)
        conn.send(frame)
        if not event.wait(timeout):
            conn.pending.pop(frame['id'], None)
            return {'error': '成员响应超时'}
        return box[0].get('payload') or {}

    def _flush_queue(self, conn):
        now = time.time()
        queued, conn.queue = conn.queue, []
        for expire, frame in queued:
            if expire >= now:
                conn.send(frame)

    def broadcast_revocation(self):
        snap = hub_revocations().snapshot()
        with self._lock:
            conns = list(self.connections.values())
        for conn in conns:
            try:
                conn.send({'type': 'revoke.update', 'payload': snap})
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
    reg = registry()
    now = time.time()
    return [{'id': c.member_id, 'name': c.name,
             'online': now - c.last_seen <= OFFLINE_AFTER_SEC,
             'lastSeen': int(c.last_seen), 'scope': c.scope}
            for c in list(reg.connections.values())]


def register(app, sock):
    """挂载 /api/federation/ws: 先下发一次性 challenge, 成员回 hello 验签,
    之后信封帧双向多路复用。鉴权全在 hello 签名, 无 Cookie/token。"""
    if sock is None:
        return

    def ws_federation(ws):
        reg = registry()
        send_lock = threading.Lock()

        def send(frame):
            with send_lock:
                ws.send(json.dumps(frame, ensure_ascii=False))

        try:
            send({'type': 'challenge',
                  'payload': {'challenge': reg.issue_challenge(),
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
                send({'type': 'error', 'payload': {'error': why}})
                return
            events.log('federation.ws', conn.member_id, 'ok', '成员 WS 已连接', '')
            while True:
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
            with reg._lock:
                for mid, conn in list(reg.connections.items()):
                    if conn.send is send:
                        conn.last_seen = 0

    sock.route('/api/federation/ws')(ws_federation)
