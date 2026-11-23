# -*- coding: utf-8 -*-
"""ACP 会话模型切换（反馈 7374cc89，i7 调度主控定位）。

kimi 的 acp 子命令忽略全局 --model 传参：任务指定了模型时，会话仍按默认
模型跑——按模型派活/读图/计费通道选择全部失效。官方切换方式是在
session/new（或 session/load）之后调用扩展方法 session/set_model
（等价 set_config_option）。不支持该扩展的旧版 kimi 按原模型继续，
容错口径与 session/set_mode 一致。
"""


def applyModel(request, sessionId, model):
    """request = AcpSession._request；model 为空不调用。扩展缺失按默认模型。

    键名防御：kimi 文档写 'model'（等价 set_config_option 的 configId:'model'），
    ACP 标准写 'modelId'——两个都发，服务端各取所需，错键不再无声失效。
    """
    if not model:
        return
    try:
        request('session/set_model',
                {'sessionId': sessionId, 'model': model, 'modelId': model},
                timeout=10)
    except RuntimeError:
        pass   # 旧版 kimi 无此扩展：沿用默认模型（CLI --model 在 acp 下无效）
