# -*- coding: utf-8 -*-
"""会话守护进程缺省值 — 不允许"配置没写就退回 web 进程内"的兜底。

2026-11-17 事故：成员 config 里 sessiondUrl=""（daemon 明明在跑），web 静默
把终端会话跑在自己进程里；升级换代码杀掉 app.py，主人所有 local 会话一起没了。
现在缺省即标准端口，守护进程不在就是 502，由 watchdog 拉起。
"""
import config


def test_missing_key_defaults_to_standard_ports(monkeypatch):
    monkeypatch.setattr(config, 'load', lambda: {})
    assert config.getSessiondUrl('local') == 'http://127.0.0.1:6791'
    assert config.getSessiondUrl('ssh') == 'http://127.0.0.1:6792'


def test_empty_string_is_not_a_fallback(monkeypatch):
    # 老配置里写成空串也不再意味着"进程内"
    monkeypatch.setattr(config, 'load', lambda: {'sessiondUrl': '',
                                                 'sshSessiondUrl': ''})
    assert config.getSessiondUrl('local') == 'http://127.0.0.1:6791'
    assert config.getSessiondUrl('ssh') == 'http://127.0.0.1:6792'


def test_explicit_url_wins_and_port_follows(monkeypatch):
    monkeypatch.setattr(config, 'load',
                        lambda: {'sessiondUrl': 'http://127.0.0.1:7001/',
                                 'sshSessiondUrl': 'http://10.0.0.9:7002'})
    assert config.getSessiondUrl('local') == 'http://127.0.0.1:7001'
    assert config.getSessiondPort('local') == 7001
    assert config.getSessiondPort('ssh') == 7002
