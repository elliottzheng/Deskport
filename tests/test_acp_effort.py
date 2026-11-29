# -*- coding: utf-8 -*-
"""ACP 模型切换后的 effort 默认值（反馈 5c717b66 的前置修）。

set_model 不会自动套用新模型的 default_effort（实测切到 glm-5.3-flash 后
thinking 仍是上一个模型的 high）；applyModel 要在切模型成功后补一条
session/set_config_option(configId='thinking')。
"""
from agent_node import acp_session_model as m


class Recorder:
    def __init__(self, fail_model=False):
        self.calls = []
        self.fail_model = fail_model

    def __call__(self, method, params, timeout=0):
        self.calls.append((method, params))
        if method == 'session/set_model' and self.fail_model:
            raise RuntimeError('unsupported')


def test_apply_model_sets_default_effort(monkeypatch):
    monkeypatch.setattr(m, 'defaultEffortFor', lambda model: 'max')
    rec = Recorder()
    m.applyModel(rec, 's1', 'zhipuai-coding-plan/glm-5.3-flash')
    assert [c[0] for c in rec.calls] == ['session/set_model',
                                         'session/set_config_option']
    assert rec.calls[0][1] == {'sessionId': 's1',
                               'model': 'zhipuai-coding-plan/glm-5.3-flash',
                               'modelId': 'zhipuai-coding-plan/glm-5.3-flash'}
    assert rec.calls[1][1] == {'sessionId': 's1', 'configId': 'thinking',
                               'value': 'max'}


def test_explicit_effort_overrides_default(monkeypatch):
    monkeypatch.setattr(m, 'defaultEffortFor', lambda model: 'high')
    rec = Recorder()
    m.applyModel(rec, 's1', 'zhipuai-coding-plan/glm-5.3-flash', 'max')
    assert [c[0] for c in rec.calls] == ['session/set_model',
                                         'session/set_config_option']
    assert rec.calls[1][1]['value'] == 'max'


def test_no_default_effort_only_switches_model(monkeypatch):
    monkeypatch.setattr(m, 'defaultEffortFor', lambda model: '')
    rec = Recorder()
    m.applyModel(rec, 's1', 'some/model')
    assert [c[0] for c in rec.calls] == ['session/set_model']


def test_model_switch_failure_skips_effort(monkeypatch):
    monkeypatch.setattr(m, 'defaultEffortFor', lambda model: 'high')
    rec = Recorder(fail_model=True)
    m.applyModel(rec, 's1', 'old/model')
    assert [c[0] for c in rec.calls] == ['session/set_model']


def test_default_effort_read_from_config(tmp_path, monkeypatch):
    cfg = tmp_path / 'config.toml'
    cfg.write_text('[models."a/b"]\ndefault_effort = "max"\n'
                   '[models."c/d"]\nprovider = "x"\n', encoding='utf-8')
    monkeypatch.setattr(m, 'CONFIG_PATH', str(cfg))
    assert m.defaultEffortFor('a/b') == 'max'
    assert m.defaultEffortFor('c/d') == ''
    assert m.defaultEffortFor('') == ''