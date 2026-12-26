# -*- coding: utf-8 -*-
"""联邦凭证密码学: 纯 Python Ed25519 (RFC 8032) + 签名声明票据。

为什么纯 Python: 仓库依赖刻意精简 (无 cryptography), 联邦握手/票据
验签频率低 (连接建立 + 直连请求), 纯 Python 实现足够; 私钥不出本机,
签名/验签只在本机进程内发生。实现按 RFC 8032 参考算法, 含点压缩/
解压与小阶点拒绝, 测试用 RFC 8032 官方向量锁定。
"""
import base64
import hashlib
import json
import secrets
import time

_b = 256
_q = 2 ** 255 - 19
_l = 2 ** 252 + 27742317777372353535851937790883648493
_d = (-121665 * pow(121666, _q - 2, _q)) % _q
_I = pow(2, (_q - 1) // 4, _q)


def _H(m):
    return hashlib.sha512(m).digest()


def _expmod(b, e):
    return pow(b, e, _q)


def _inv(x):
    return pow(x, _q - 2, _q)


def _xrecover(y):
    xx = (y * y - 1) * _inv(_d * y * y + 1)
    x = pow(xx, (_q + 3) // 8, _q)
    if (x * x - xx) % _q != 0:
        x = (x * _I) % _q
    if (x * x - xx) % _q != 0:
        raise ValueError('point not on curve')
    if x % 2 != 0:
        x = _q - x
    return x


_By = (4 * _inv(5)) % _q
_Bx = _xrecover(_By)
_B = [_Bx % _q, _By % _q]


def _edwards(P, Q):
    x1, y1 = P
    x2, y2 = Q
    denom = _inv(1 + _d * x1 * x2 * y1 * y2)
    x3 = (x1 * y2 + x2 * y1) * denom
    denom2 = _inv(1 - _d * x1 * x2 * y1 * y2)
    y3 = (y1 * y2 + x1 * x2) * denom2
    return [x3 % _q, y3 % _q]


def _scalarmult(P, e):
    # 扩展坐标 (X,Y,Z,T) 避免每步求逆: 纯 Python 从 ~600ms 降到 ~50ms
    def add(P, Q):
        X1, Y1, Z1, T1 = P
        X2, Y2, Z2, T2 = Q
        A = (Y1 - X1) * (Y2 - X2) % _q
        Bv = (Y1 + X1) * (Y2 + X2) % _q
        C = 2 * _d * T1 * T2 % _q
        D = 2 * Z1 * Z2 % _q
        E = (Bv - A) % _q
        F = (D - C) % _q
        G = (D + C) % _q
        H = (Bv + A) % _q
        return (E * F % _q, G * H % _q, F * G % _q, E * H % _q)
    def dbl(P):
        X1, Y1, Z1, T1 = P
        A = X1 * X1 % _q
        Bv = Y1 * Y1 % _q
        C = 2 * Z1 * Z1 % _q
        D = (-A) % _q
        E = ((X1 + Y1) ** 2 - A - Bv) % _q
        G = (D + Bv) % _q
        F = (G - C) % _q
        H = (D - Bv) % _q
        return (E * F % _q, G * H % _q, F * G % _q, E * H % _q)
    Q = (0, 1, 1, 0)
    R = (P[0] % _q, P[1] % _q, 1, P[0] * P[1] % _q)
    while e > 0:
        if e & 1:
            Q = add(Q, R)
        R = dbl(R)
        e >>= 1
    zi = _inv(Q[2])
    return [Q[0] * zi % _q, Q[1] * zi % _q]


def _encodeint(y):
    return y.to_bytes(32, 'little')


def _encodepoint(P):
    bits = [(P[1] >> i) & 1 for i in range(255)] + [P[0] & 1]
    out = bytearray(32)
    for i in range(256):
        if bits[i]:
            out[i // 8] |= 1 << (i % 8)
    return bytes(out)


def _decodeint(s):
    return int.from_bytes(s, 'little')


def _decodepoint(s):
    if len(s) != 32:
        raise ValueError('bad point length')
    y = int.from_bytes(s, 'little') & ((1 << 255) - 1)
    sign = (s[31] >> 7) & 1
    if y >= _q:
        raise ValueError('y out of range')
    x = _xrecover(y)
    if x & 1 != sign:
        x = _q - x
    P = [x, y]
    # 曲线方程复核 + 小阶点拒绝 (防伪造签名走小子群)
    if (-x * x + y * y - 1 - _d * x * x * y * y) % _q != 0:
        raise ValueError('point not on curve')
    if _scalarmult(P, 8) == [0, 1]:   # 含单位元: 小阶点一律拒绝 (审计 P0)
        raise ValueError('small order point')
    return P


def _secret_expand(seed):
    h = _H(seed)
    a = int.from_bytes(h[:32], 'little')
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def generate_keypair():
    """返回 (seed_bytes32, public_bytes32)。seed 即私钥材料, 只存本机。"""
    seed = secrets.token_bytes(32)
    return seed, public_from_seed(seed)


def public_from_seed(seed):
    a, _ = _secret_expand(seed)
    return _encodepoint(_scalarmult(_B, a))


def sign(seed, msg):
    a, prefix = _secret_expand(seed)
    pub = _encodepoint(_scalarmult(_B, a))
    r = _decodeint(_H(prefix + msg)) % _l
    R = _encodepoint(_scalarmult(_B, r))
    S = (r + _decodeint(_H(R + pub + msg)) * a) % _l
    return R + _encodeint(S)


def verify(public, msg, sig):
    try:
        if len(public) != 32 or len(sig) != 64:
            return False
        R = _decodepoint(sig[:32])
        A = _decodepoint(public)
        # 小阶/单位元公钥或 R 可伪造签名 (审计 P1): 8*P 为单位元即小阶, 拒绝
        if _scalarmult(A, 8) == [0, 1] or _scalarmult(R, 8) == [0, 1]:
            return False
        S = _decodeint(sig[32:])
        if S >= _l:
            return False
        h = _decodeint(_H(sig[:32] + public + msg)) % _l
        return _scalarmult(_B, S) == _edwards(R, _scalarmult(A, h))
    except (ValueError, ZeroDivisionError):
        return False


def is_valid_public(public):
    """公钥须为曲线上大阶点 (join 登记时校验, 防单位元冒充)。"""
    try:
        return len(public) == 32 and _decodepoint(public) is not None
    except (ValueError, ZeroDivisionError, TypeError):
        return False


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def b64u_decode(text):
    pad = '=' * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


# ---- 签名声明票据 (Hub 直连票据 / 握手签名共用) ----

TICKET_TTL_SEC = 24 * 3600          # Zheng 2026-12-26 拍板: 1 天
CLOCK_SKEW_SEC = 300                # 验签时钟容忍 ±5 分钟


def issue_ticket(seed, claims, ttl=TICKET_TTL_SEC, now=None):
    """Hub 用签名私钥签发声明票据: base64u(json).base64u(sig)。"""
    now = int(time.time() if now is None else now)
    body = dict(claims)
    body.setdefault('iat', now)
    body.setdefault('exp', now + int(ttl))
    body.setdefault('jti', secrets.token_hex(8))
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':')).encode('utf-8')
    return b64u(raw) + '.' + b64u(sign(seed, raw)), body


def verify_ticket(public, ticket, now=None, skew=CLOCK_SKEW_SEC):
    """验签+有效期; 通过返回 claims dict, 否则 None。"""
    if not isinstance(ticket, str) or len(ticket) > 4096:
        return None
    try:
        raw_b64, sig_b64 = ticket.split('.', 1)
        raw = b64u_decode(raw_b64)
        sig = b64u_decode(sig_b64)
    except (ValueError, TypeError):
        return None
    if not verify(public, raw, sig):
        return None
    try:
        claims = json.loads(raw.decode('utf-8'))
        if not isinstance(claims, dict):
            return None
        exp, iat = int(claims.get('exp') or 0), int(claims.get('iat') or 0)
    except (ValueError, TypeError, AttributeError):
        return None
    now = int(time.time() if now is None else now)
    if exp + skew < now or iat - skew > now:
        return None
    return claims
