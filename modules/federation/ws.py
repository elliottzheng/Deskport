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
from modules import events
from modules.federation import crypto as fc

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
    return actors.get(prefix, 'deny')   # 未知 actor 前缀 fail-closed (审计 P1)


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


def intersect_scope(old, new):
    """scope.update 全字段交集 (P2-1): 只能收紧, 不能新增/扩权。"""
    rank = {'none': 0, 'read': 1, 'write': 2, 'full-scope': 3, 'deny': -1}
    out = json.loads(json.dumps(old))
    for key in ('tasks', 'exec', 'files'):
        if rank[new['capabilities'][key]] < rank[old['capabilities'][key]]:
            out['capabilities'][key] = new['capabilities'][key]
    for key in ('terminal', 'update'):
        out['capabilities'][key] = bool(old['capabilities'][key]
                                        and new['capabilities'][key])
    out['capabilities']['apps'] = [a for a in new['capabilities']['apps']
                                   if a in old['capabilities']['apps']]
    out['nodes'] = [n for n in new['nodes'] if n in old['nodes']] or old['nodes'][:0]
    actors = {}
    for name, tier in new['actors'].items():
        if name in old['actors']:
            actors[name] = tier if rank[tier] < rank[old['actors'][name]] \
                else old['actors'][name]
    out['actors'] = actors
    return out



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
            return {'version': self.version, 'actors': sorted(self.actors),
                    'jtis': sorted(self.jtis)}

    def apply(self, snapshot):
        """成员侧应用 Hub 下发: 只接受更新版本; 畸形输入忽略不断连。"""
        if not isinstance(snapshot, dict):
            return False
        try:
            version = int(snapshot.get('version') or 0)
        except (TypeError, ValueError):
            return False
        def _clean(rows):
            return {str(r)[:200] for r in rows if isinstance(r, str)} \
                if isinstance(rows, list) else set()
        with self._lock:
            if version <= self.version:
                return False
            self.version = version
            self.actors = _clean(snapshot.get('actors')) & set(
                list(_clean(snapshot.get('actors')))[:10000])
            self.jtis = set(list(_clean(snapshot.get('jtis')))[:10000])
            self._save()
            return True

    def is_revoked(self, claims):
        return (claims.get('actor') in self.actors
                or claims.get('jti') in self.jtis)

    def snapshot(self):
        with self._lock:
            return {'version': self.version, 'actors': sorted(self.actors),
                    'jtis': sorted(self.jtis)}

    def _save(self):
        if not self._path:
            return
        tmp = self._path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'version': self.version, 'actors': sorted(self.actors), 'jtis': sorted(self.jtis)}, f)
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
    if not member:
        raise ValueError('直连票据必须绑定 member')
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
    try:
        public = pinned_hub_public if isinstance(pinned_hub_public, bytes) \
            else fc.b64u_decode(str(pinned_hub_public or ''))
    except (TypeError, ValueError):
        return None, '钉扎 Hub 公钥格式错误'
    claims = fc.verify_ticket(public, ticket)
    if claims is None:
        return None, '票据验签失败或已过期'
    if not claims.get('iss'):
        return None, '票据缺 iss'
    bound = claims.get('member') or ''
    if not bound or not member_id or bound != member_id:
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


# 直连票据端点分档 (Gemini P1-1): 管理面端点只有 full-scope 票据可打,
# write 不再直接等同 SCOPE_FULL; read 只打 GET 只读端点。
_TICKET_FULL_ONLY = ('/api/agent/federation/invite',
                     '/api/agent/federation/join-out',
                     '/api/agent/federation/remove-member',
                     '/api/agent/federation/direct-ticket',
                     '/api/agent/federation/update-all',
                     '/api/agent/announce')
# 方法敏感的管理面: GET 只读放行 (leads_api: 任何有效令牌可自查),
# 非 GET (自助注册认领) 只有 full-scope
_TICKET_FULL_ONLY_WRITE = ('/api/agent/lead',)


def direct_ticket_allows(tier, method, path, scope='full'):
    """票据档位 -> 端点放行判定。返回 (ok, why, need): need 是拒绝时
    所需档位 (read 打业务写端点只需 write, 管理面才需 full-scope)。
    read: 仅 GET 且非管理面 (hosts/skills/update-status/share 只读等);
    write: 业务写端点 (exec/sftp/sessions/share/upload/tasks) 可打,
    管理面 (联邦邀请/删成员/发新票/全机群更新/公告/主管注册) 不可;
    full-scope: 全放行。scope 是端点要求的令牌 scope (full/share/upload)。"""
    tier = {'read-only': 'read', 'full': 'full-scope'}.get(tier, tier)
    if tier == 'full-scope':
        return True, '', ''
    if tier not in ('read', 'write'):
        return False, '直连票据档位 %s 不可访问' % (tier or '(空)'), 'full-scope'
    method = str(method or '').upper()
    if any(path == p or path.startswith(p + '/')
           for p in _TICKET_FULL_ONLY) or (
            method != 'GET' and any(
                path == p or path.startswith(p + '/')
                for p in _TICKET_FULL_ONLY_WRITE)):
        return (False, '直连票据档位 %s 不可访问管理端点 %s' % (tier, path),
                'full-scope')
    if tier == 'read' and method != 'GET':
        return False, '直连票据档位 read 不可写', 'write'
    return True, '', ''


# ---------------------------------------------------------------- Hub 注册表

def hello_signed_bytes(payload):
    """hello 全字段签名材料: challenge/memberId/name/ts/scope 全部覆盖,
    防截获帧改 ts/scope 重放 (审计 P0)。"""
    keys = ['challenge', 'memberId', 'name', 'ts', 'scope', 'protocol']
    if 'report' in payload:     # 健康回报纳入签名; 旧成员不发则不纳入 (兼容)
        keys.append('report')
    body = {k: payload.get(k) for k in keys}
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')



def frame_signed_bytes(frame):
    """Hub 下行帧签名材料: id/type/replyTo/ts/actor/nonce/payload 全覆盖。"""
    body = {k: frame.get(k) for k in
            ('id', 'type', 'replyTo', 'ts', 'actor', 'nonce', 'payload')}
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')


def sign_frame(frame):
    """Hub 对下行帧签名 (P0-1): 补 ts/nonce 后用 Hub 私钥签。"""
    frame = dict(frame)
    frame.setdefault('id', 'hub-' + secrets.token_hex(6))
    frame['ts'] = int(time.time())
    frame['nonce'] = secrets.token_hex(16)
    frame['sig'] = fc.b64u(fc.sign(hub_signing_seed(),
                                   frame_signed_bytes(frame)))
    return frame


def verify_frame(frame, pinned_public_b64):
    """成员验 Hub 下行帧: 签名 + 时间窗。返回 (ok, why)。"""
    if not isinstance(frame, dict) or not pinned_public_b64:
        return False, '无钉扎 Hub 公钥'
    try:
        ts = float(frame.get('ts') or 0)
        sig = fc.b64u_decode(str(frame.get('sig') or ''))
        public = fc.b64u_decode(str(pinned_public_b64))
    except (TypeError, ValueError):
        return False, '帧签名格式错误'
    if abs(time.time() - ts) > fc.CLOCK_SKEW_SEC:
        return False, '帧时间窗外'
    if not frame.get('nonce'):
        return False, '帧缺 nonce'
    if not fc.verify(public, frame_signed_bytes(frame), sig):
        return False, 'Hub 帧验签失败'
    return True, ''


def revocations_snapshot():
    return hub_revocations().snapshot()


def __getattr__(name):
    # Hub 面拆到 federation_ws_hub, 这里转发保持旧 import 路径
    if name in ('HubRegistry', 'MemberConnection', 'registry', 'ws_status',
                'register'):
        from modules.federation import ws_hub as federation_ws_hub
        return getattr(federation_ws_hub, name)
    raise AttributeError(name)
