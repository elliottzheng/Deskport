# -*- coding: utf-8 -*-
"""任务/工作项 effort 校验（反馈 5c717b66）。"""
import pytest

from modules import agent_nodes, task_effort


def test_normalize_accepts_known_and_empty():
    assert task_effort.normalize('') == ('', '')
    assert task_effort.normalize(None) == ('', '')
    assert task_effort.normalize('HIGH') == ('high', '')
    assert task_effort.normalize('max') == ('max', '')


def test_normalize_rejects_unknown():
    effort, err = task_effort.normalize('turbo')
    assert effort == '' and 'effort' in err


def test_validate_uses_node_model_efforts(monkeypatch):
    monkeypatch.setattr(agent_nodes, 'nodeModelEfforts',
                        lambda node, model: ['low', 'high', 'max'])
    assert task_effort.validate('ai-xmyz', 'm', 'max') == ('', ['low', 'high', 'max'])
    err, opts = task_effort.validate('ai-xmyz', 'm', 'medium')
    assert '不支持' in err and opts == ['low', 'high', 'max']


def test_validate_allows_off_and_unknown_models(monkeypatch):
    monkeypatch.setattr(agent_nodes, 'nodeModelEfforts',
                        lambda node, model: ['high', 'max'])
    assert task_effort.validate('n', 'm', 'off')[0] == ''
    monkeypatch.setattr(agent_nodes, 'nodeModelEfforts', lambda node, model: [])
    assert task_effort.validate('old-node', 'm', 'medium')[0] == ''