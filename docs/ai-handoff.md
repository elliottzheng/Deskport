# 交接文档

最后更新时间：2026-12-25 07:57:11
当前状态：实现、验证与提交完成，进入结构化交付

## 当前状态

- 分支：`wi/wi-d11a51`
- 基线提交：`d43c336`
- 本次目标：外部智能体令牌绑定的主管记录被删除后，可通过 `POST /api/agent/lead` 自助恢复。
- 工作树现有改动已保留；`.wi-spec.md` 为任务开始前已有的平台规格改动，不纳入本次提交。

## 完成内容

- `GET /api/agent/lead`：有效绑定响应不变；未绑定返回 `{lead:null}`；悬空绑定返回 `{lead:null,danglingLead:<旧主管id>}`。
- `POST /api/agent/lead`：全权智能体令牌携带悬空绑定时，先清理失效 `lead` 并审计 `lead.token.unbound`（`reason=dangling`），再按现有规则创建/绑定主管；201 响应增加 `clearedDangling`。
- 创建任务的悬空绑定 403 门禁保持原样；受限、联邦、设备令牌的 403 语义保持。
- 更新 `docs/agent-api.md` 与 `docs/settings.md` 的自查/注册契约。
- 补充悬空自查、任务 403、自助恢复、审计及受限令牌不清理绑定的测试。

## 验证结果

- 定向测试：`30 passed in 8.59s`
  - `tests/test_leads_api.py`
  - `tests/test_leads_self_register.py`
- 全量测试：`2069 passed, 0 failed, 1 skipped in 129.2s`，`ALL PASS`
  - 命令：`E:/事项/远程/web-platform-dev/.venv/Scripts/python.exe tools/run_tests.py --jobs 8 --basetemp-root C:/Users/ZYL/AppData/Local/Temp/wi-d11a51-full-final-20261225`
  - 197 个文件分 8 组，collect-only 基线 2070 条，分组合计 2070 条，数量一致。
- 结构门禁：`0 errors, 87 warnings`
  - 命令：`E:/事项/远程/web-platform-dev/.venv/Scripts/python.exe tools/check_structure.py`
  - `modules/leads_api.py` 为 407 行，满足存量只减不增的 409 行上限。
- `git diff --check`：通过。

## 真实 API 调用证据

使用隔离配置与真实 Flask 应用路由（`test_client`，实际经过鉴权、业务逻辑和存储）：

```text
GET /api/agent/lead -> 200
{"danglingLead":"ld_deadbeef","lead":null}

POST /api/tasks -> 403
{"error":"主管 ld_deadbeef 不存在（令牌绑定的主管记录缺失），不能再派活","lead":"ld_deadbeef","status":""}

POST /api/agent/lead {"name":"Muse","project":"课题"} -> 201
{"claimed":0,"clearedDangling":"ld_deadbeef","lead":{"id":"ld_e37d980d","kind":"external","name":"Muse","parent":"human","project":"课题","status":"active"}}

GET /api/agent/lead -> 200
{"lead":{"id":"ld_e37d980d","kind":"external","name":"Muse","parent":"human","project":"课题","status":"active"}}
```

## 未完成事项

- 无；平台交付由 `submit_result` 完成。

## 风险

- 独立 HTTP 服务启动审批被取消，未启动额外服务进程；API 证据来自真实 Flask 路由调用，临时验证文件已清理。
- 结构门禁仍有 87 条存量 warning，本次无新增 error。

## 下一步

- 使用当前分支 HEAD 调用 `submit_result`，不推送、不合并。

## 关键提交与路径

- 基线：`d43c336 change(tasks): default new tasks to auto mode`
- 本次交付提交：`fix(leads): recover dangling lead bindings`（提交后以 `git log -1` 为准）
- 主要路径：`modules/leads_api.py`、`tests/test_leads_api.py`、`tests/test_leads_self_register.py`、`docs/agent-api.md`、`docs/settings.md`
