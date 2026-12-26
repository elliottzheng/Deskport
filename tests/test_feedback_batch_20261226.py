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
