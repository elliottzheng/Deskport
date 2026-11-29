# -*- coding: utf-8 -*-
"""任务/工作项推理强度（effort）校验（反馈 5c717b66）。

effort 是会话级 ACP thinking 配置（off/minimal/low/medium/high/xhigh/max，
随模型支持范围）。中枢按执行点上报名 `modelEfforts` 校验；旧节点没上报就
放行，由 worker 落地时按扩展缺失容错（不影响任务本身）。
"""
ALLOWED = ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')


def normalize(raw):
    """返回 (effort, error)；空值合法（= 用模型默认）。"""
    text = str(raw or '').strip().lower()
    if not text:
        return '', ''
    if text not in ALLOWED:
        return '', 'effort 只能是 %s' % ' / '.join(ALLOWED)
    return text, ''


def validate(node, model, effort):
    """按执行点上报名校验；返回 (error, supported)。未知模型/旧节点放行。"""
    if not effort:
        return '', []
    try:
        from modules import agent_nodes
        supported = agent_nodes.nodeModelEfforts(node, model)
    except Exception:
        supported = []
    if supported and effort not in supported and effort != 'off':
        return ('执行点 %s 的模型 %s 不支持 effort=%s（可选：%s）'
                % (node, model or '-', effort, ' / '.join(supported))), supported
    return '', supported