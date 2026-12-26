# -*- coding: utf-8 -*-
"""联邦子包（Gemini 四次复审下一迭代自 modules/ 平铺迁入）。

core=成员拉取/广播与传输分发，ws/ws_hub/client=WS 反向通道，
transport=Pull/Ws 统一 call，update*=成员更新推送，join/member/
queue/report/challenge/crypto/write/node_health/download 各司其职。
__init__ 不做急切导入，避免包初始化环；调用方显式引子模块。
"""
