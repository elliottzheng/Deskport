# -*- coding: utf-8 -*-
"""长命令前台限制必须进入实施/验收提示（反馈 4c212ce7）。

Bash 前台约 300s，超时被工具自动转后台会使整轮异常结束、后续轮次秒退。
模板必须明确：拆短命令/相关子集，未跑全量项写 unverified/risks。
"""
from modules import workitem_prompts as prompts


def test_platform_rules_warn_about_foreground_limit():
    assert '300s' in prompts.PLATFORM_RULES
    assert 'terminal_check' in prompts.PLATFORM_RULES
    assert 'unverified' in prompts.PLATFORM_RULES and 'risks' in prompts.PLATFORM_RULES


def test_verify_prompt_warns_and_names_unverified():
    text = prompts.verifyPrompt(
        {'branch': 'wi/x'}, {}, '.wi-spec.md', 'abc1234', 'base123', 1,
        'echo gates', 'terminal_check')
    assert '300s' in text and '未跑项写入 unverified' in text


def test_reverify_message_warns_about_long_commands():
    text = prompts.reverifyMessage('abc1234', 'base123')
    assert '300s' in text and 'unverified' in text
