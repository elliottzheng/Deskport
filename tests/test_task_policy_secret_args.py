# -*- coding: utf-8 -*-
"""反馈 3aee49c3：凭据参数不得被 inbox 自动批准，事件流先脱敏。"""
import json

import pytest

from modules import sensitive_values as sv
from modules import task_policy


@pytest.mark.parametrize('cmd', [
    'curl -H "X-Session-Token: test-token-123" http://127.0.0.1:18084/api/feedback/mine',
    'curl -H "X-Deskport-Session-Token: abcdef123456" http://127.0.0.1/api/mcp',
    'curl -H "Authorization: Bearer abcdef123456" https://example.test',
    'curl -H "Cookie: session=abcdef123456; theme=light" https://example.test',
    'export API_KEY=abcdef123456',
    'python tool.py --token abcdef123456',
])
def test_secret_args_are_denied_before_auto_approval(cmd):
    policy = {'allowCommands': [r'^'], 'default': 'allow'}
    decision, rule = task_policy.evaluate(
        policy, kind='execute', name='Bash', args={'command': cmd},
        cwd='C:/ws')
    assert decision == 'deny'
    assert rule.startswith('danger:secret-arg:')


@pytest.mark.parametrize('cmd', [
    'curl -H "Accept: application/json" https://example.test',
    'echo monkey_business=triangle',
    'python tool.py --tokenizer fast',
])
def test_non_secret_commands_still_follow_policy(cmd):
    policy = {'allowCommands': [r'^'], 'default': 'allow'}
    assert task_policy.evaluate(
        policy, kind='execute', name='Bash', args={'command': cmd},
        cwd='C:/ws') == ('allow', 'allowCommands')


def test_redacts_credential_headers_and_bearer(monkeypatch):
    monkeypatch.setattr(sv, 'pairs', lambda: ())
    cases = [
        'curl -H "X-Session-Token: <test-token>" http://127.0.0.1/x',
        'curl -H "Authorization: Bearer abcdef123456" https://example.test',
        'curl -H "Cookie: session=abcdef123456; theme=light" https://example.test',
    ]
    for text in cases:
        out = sv.redactText(text)
        assert '<redacted:suspected-secret>' in out
        assert 'test-token' not in out
        assert 'abcdef123456' not in out
    assert sv.redactText('Accept: application/json') == 'Accept: application/json'


def test_redacted_json_command_remains_valid(monkeypatch):
    monkeypatch.setattr(sv, 'pairs', lambda: ())
    raw = json.dumps({'command': 'curl -H "X-Session-Token: abcdef123456" http://x'})
    out = sv.redactText(raw)
    assert 'abcdef123456' not in out
    assert '<redacted:suspected-secret>' in json.loads(out)['command']
