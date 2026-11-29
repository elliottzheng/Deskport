# -*- coding: utf-8 -*-
"""ACP 会话模型切换（反馈 7374cc89，i7 调度主控定位）。

kimi 的 acp 子命令忽略全局 --model 传参：任务指定了模型时，会话仍按默认
模型跑——按模型派活/读图/计费通道选择全部失效。官方切换方式是在
session/new（或 session/load）之后调用扩展方法 session/set_model
（等价 set_config_option）。不支持该扩展的旧版 kimi 按原模型继续，
容错口径与 session/set_mode 一致。

切换模型后补一步 effort：模型的 default_effort 不会随 set_model 自动生效
（实测切到 glm-5.3-flash 后 thinking 仍是上一个模型的 high），要显式
session/set_config_option(configId='thinking')。默认值从 kimi 的 config.toml
读，模型没写 default_effort 就沿用当前值。
"""
import os

try:
    import tomllib
except ImportError:          # Python < 3.11（node 入口有版本守卫，正常不会）
    tomllib = None

CONFIG_PATH = os.path.join(os.path.expanduser('~'), '.kimi-code', 'config.toml')


def defaultEffortFor(model):
    """模型在 kimi config.toml 里的 default_effort；没有/读不到返回 ''。"""
    if not model or tomllib is None:
        return ''
    try:
        with open(CONFIG_PATH, 'rb') as f:
            data = tomllib.load(f)
        entry = (data.get('models') or {}).get(model) or {}
        return str(entry.get('default_effort') or '').strip()
    except (OSError, ValueError):
        return ''


def applyEffort(request, sessionId, effort):
    """显式 effort 落到会话上；扩展缺失/不支持按当前值继续。"""
    if not effort:
        return
    try:
        request('session/set_config_option',
                {'sessionId': sessionId, 'configId': 'thinking',
                 'value': effort}, timeout=10)
    except RuntimeError:
        pass


def applyDefaultEffort(request, sessionId, model):
    """把模型的 default_effort 落到会话上；没有默认值就不动。"""
    applyEffort(request, sessionId, defaultEffortFor(model))


def applyModel(request, sessionId, model, effort=''):
    """request = AcpSession._request；model 为空不调用。扩展缺失按默认模型。

    键名防御：kimi 文档写 'model'（等价 set_config_option 的 configId:'model'），
    ACP 标准写 'modelId'——两个都发，服务端各取所需，错键不再无声失效。
    effort 显式指定时优先；没指定就套模型在 config.toml 里的 default_effort。
    """
    if not model:
        return
    try:
        request('session/set_model',
                {'sessionId': sessionId, 'model': model, 'modelId': model},
                timeout=10)
    except RuntimeError:
        return   # 旧版 kimi 无此扩展：沿用默认模型（CLI --model 在 acp 下无效）
    if effort:
        applyEffort(request, sessionId, effort)
    else:
        applyDefaultEffort(request, sessionId, model)