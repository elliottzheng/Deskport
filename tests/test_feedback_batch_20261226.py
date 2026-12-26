# -*- coding: utf-8 -*-
"""2026-12-26 Feedback 批次: exec 中文解码、502 拓扑脱敏。"""
from modules.fsutil import decodeShellOut as _decodeOut
from modules.agent_federation import _redact


def test_decode_out_gbk_fallback():
    assert _decodeOut('中文输出'.encode('gbk')) == '中文输出'
    assert _decodeOut('中文输出'.encode('utf-8')) == '中文输出'
    assert _decodeOut(b'plain') == 'plain'


def test_redact_hides_member_topology():
    msg = "HTTPConnectionPool(host='10.126.126.5', port=6789) url http://10.126.126.5:6789/api"
    out = _redact(msg, 'tok-secret')
    assert '10.126.126.5' not in out and '6789' not in out
    assert _redact('token tok-secret leaked', 'tok-secret') == 'token <redacted> leaked'


def test_revocation_apply_malformed():
    from modules.federation.ws import RevocationStore
    rev = RevocationStore()
    assert rev.apply(None) is False
    assert rev.apply({'version': 'x'}) is False
    assert rev.apply({'version': 2, 'actors': ['a', 1, ['x']],
                      'jtis': 'nope'}) is True
    assert rev.is_revoked({'actor': 'a'})
    assert rev.snapshot()['version'] == 2


def test_ticket_length_cap():
    from modules.federation import crypto as fc
    seed, public = fc.generate_keypair()
    assert fc.verify_ticket(public, 'x' * 5000) is None
