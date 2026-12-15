# -*- coding: utf-8 -*-
"""提示模板的长度预算与长命令前台限制回归。

Bash 前台约 300s，超时被工具自动转后台会使整轮异常结束、后续轮次秒退。
模板必须明确：拆短命令/相关子集，未跑全量项写 unverified/risks。
"""
import pytest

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


def test_impl_prompt_reserves_fixed_body_budget_for_long_spec():
    specText = '规' * 3548 + '规格末尾标记'
    assert len(specText) == 3554
    wi = {
        'title': '修复工作项提示预算',
        'worktree': r'E:\repo\worktree',
        'branch': 'wi/budget',
        'footprint': ['modules/%s%d.py' % ('长文件名' * 20, i) for i in range(8)],
    }
    project = {'mainBranch': 'main', 'setupNotes': '项目边界' * 300}
    specBlock = prompts.specRef(wi['worktree'], '', specText)[0]
    assert '【规格全文】' in specBlock

    text = prompts.implPrompt(wi, project, specBlock)

    assert len(text) <= 4000
    for marker in ('【目标】', '【仓库与分支】', '预计改动足迹',
                   '【项目边界】', '【平台强制规则】', '【交付】'):
        assert marker in text
    assert '【规格】' in text and '.wi-spec.md' in text
    assert '【规格全文】' not in text
    assert '规格末尾标记' not in text
    assert '- 预计改动足迹：%s' % '、'.join(wi['footprint']) in text
    assert '【项目边界】%s' % project['setupNotes'] in text
    assert text.endswith('questions（平台会转给主管）。')


def test_impl_prompt_still_inlines_short_spec():
    wi = {
        'title': '短规格',
        'worktree': r'E:\repo\worktree',
        'branch': 'wi/short',
        'footprint': ['modules/workitem_prompts.py'],
    }
    project = {'mainBranch': 'main', 'setupNotes': '只改声明足迹'}
    specBlock = prompts.specRef(wi['worktree'], '', '短规格内容')[0]

    text = prompts.implPrompt(wi, project, specBlock)

    assert '【规格全文】\n短规格内容' in text
    assert '.wi-spec.md' not in text
    assert len(text) <= 4000


def test_impl_prompt_switches_to_file_ref_one_char_over_budget():
    wi = {
        'title': '预算边界',
        'worktree': r'E:\repo\worktree',
        'branch': 'wi/boundary',
        'footprint': ['modules/workitem_prompts.py'],
    }
    project = {'mainBranch': 'main', 'setupNotes': '只改声明足迹'}
    fixedLength = len(prompts.implPrompt(wi, project, ''))
    header = '【规格全文】\n'
    specText = '规' * (4000 - fixedLength - len(header))

    exactBlock = prompts.specRef(wi['worktree'], '', specText)[0]
    exactText = prompts.implPrompt(wi, project, exactBlock)
    overBlock = prompts.specRef(wi['worktree'], '', specText + '多')[0]
    overText = prompts.implPrompt(wi, project, overBlock)

    assert len(exactText) == 4000
    assert exactText.startswith('【目标】预算边界\n\n【规格全文】\n')
    assert len(overText) <= 4000
    assert '【规格】' in overText and '.wi-spec.md' in overText
    assert '【规格全文】' not in overText


def test_impl_prompt_keeps_spec_path_file_reference():
    wi = {'worktree': r'E:\repo\worktree', 'branch': 'wi/path'}
    specBlock = prompts.specRef(wi['worktree'], '/tmp/spec.md', '')[0]

    text = prompts.implPrompt(wi, {}, specBlock)

    assert '【规格】/tmp/spec.md' in text
    assert '.wi-spec.md' in text


def test_impl_prompt_rejects_overlong_fixed_body():
    wi = {'title': '题' * 5000, 'worktree': r'E:\repo\worktree'}
    specBlock = prompts.specRef(wi['worktree'], '', '短规格')[0]

    with pytest.raises(ValueError, match='固定正文超长'):
        prompts.implPrompt(wi, {}, specBlock)


def test_impl_prompt_rejects_overlong_plain_spec_block():
    wi = {'worktree': r'E:\repo\worktree'}

    with pytest.raises(ValueError, match='实施提示超长'):
        prompts.implPrompt(wi, {}, '规' * 4000)


def test_impl_prompt_rejects_fixed_body_without_room_for_spec_ref():
    wi = {'worktree': r'E:\repo\worktree'}
    fixedLength = len(prompts.implPrompt(wi, {}, ''))
    refLength = len(prompts.specRef(wi['worktree'], '', '规' * 4000)[0])
    defaultTitle = '完成本工作项'
    titleLength = len(defaultTitle) + 4000 - fixedLength - refLength + 1
    wi['title'] = '题' * titleLength
    specBlock = prompts.specRef(wi['worktree'], '', '规' * 4000)[0]

    with pytest.raises(ValueError, match='无法容纳规格引用'):
        prompts.implPrompt(wi, {}, specBlock)
