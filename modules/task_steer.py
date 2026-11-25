# -*- coding: utf-8 -*-
"""轮中插话（M3：反馈 ece9ba87）：POST /message 带 steer=true 时，把消息
直接注入正在执行的当前轮——不排队、不打断。

现状核查结论：ACP 现行子集（initialize / session/new / session/prompt /
session/cancel …）没有轮中注入通道——prompt 以回合为界，回合内第二个 prompt
是协议错误；agent_node/acp_session 与 modules/kimi_acp 都没有 steering 能力。
所以执行端不支持时如实返回 409 + 说明，不许假成功。

接入方式：执行端（客户端）将来提供注入能力时，暴露 steer(text) 方法即自动
接入（supportsSteer 探测）；在那之前三种客户端（KimiAcp / RemoteAcpClient /
FederationTaskClient）都走 409。steer 缺省 false，行为完全不变；steer=true
但会话不在运行时消息照常立即投递（那正是调用方要的效果）。
"""

from modules import tasks_store as store

STEER_UNSUPPORTED = '当前执行端不支持轮中插话（steer）'
STEER_HINT = ('ACP 会话没有轮中注入通道（prompt 以回合为界）：要立即生效请用'
              ' mode=steer（打断当前轮后投递）；要不打断请用 mode=queue'
              '（本轮结束后投递）')


def supportsSteer(client):
    """执行端是否提供轮中注入能力（客户端暴露 steer(text) 即算）。"""
    return callable(getattr(client, 'steer', None))


def handle(task, text, by='', agent=None):
    """steer=true 且会话 running 时的分流（tasks_api.deliverMessage 调用）。

    只处理「有活客户端且正在跑」的情形；返回 (payload, status)：
    409 = 执行端不支持（如实，不假成功）；202 = 已注入；502 = 注入调用失败。
    """
    client = (agent or {}).get('client')
    if not supportsSteer(client):
        return ({'error': STEER_UNSUPPORTED + '：' + STEER_HINT,
                 'steerSupported': False}), 409
    try:
        client.steer(text)
    except Exception as e:
        return ({'error': '轮中插话失败: %s' % str(e)[:200],
                 'steerSupported': True}), 502
    store.repo.append_event(task, 'user', text=text, steer=True,
                            **({'by': by} if by else {}))
    store.repo.append_event(task, 'status',
                            text='主控插话，已注入当前轮（不打断、不排队）')
    return ({'steered': True, 'injected': True}), 202
