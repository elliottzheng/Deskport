# -*- coding: utf-8 -*-
"""ACP 命令行回归：`--model` 必须是 acp 之前的全局选项。

2026-11-26 线上实测：kimi 2.7.3 对 `acp --model` 报 unknown option 并
退出，worker 只看到"ACP 进程已退出"，所有本地会话创建失败。
"""
import os
import sys

import pytest

NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'agent_node')


@pytest.fixture(autouse=True)
def _nodePath():
    sys.path.insert(0, NODE_DIR)
    yield
    try:
        sys.path.remove(NODE_DIR)
    except ValueError:
        pass


def test_modelFlagBeforeSubcommand():
    from acp_session import acpCommand
    assert acpCommand('kimi.exe', 'm-fast') == [
        'kimi.exe', '--model', 'm-fast', 'acp']


def test_noModelKeepsPlainAcp():
    from acp_session import acpCommand
    assert acpCommand('kimi.exe', '') == ['kimi.exe', 'acp']