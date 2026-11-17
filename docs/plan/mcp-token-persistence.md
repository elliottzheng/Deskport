# 构思：MCP 会话令牌持久化（task_result_mcp 内存态根治）

> 状态：构思稿（未拍板、未实施）。落盘日期：2026-11-17
> 触发事实：2026-11-17 事故复盘发现 `modules/task_result_mcp.py` 的令牌表
> `_tokens`/`_byTask` 只在 web 进程内存——web 一重启全部作废，而 node 上的 agent
> 会话设计上就活在 web 生命周期之外，令牌寿命与会话寿命焊死。
> 本文"已核实"指对照过当前代码；"未核实"指推断，实施前要验证。

---

## 1. 问题（已核实）

现状 API（`task_result_mcp.py:125-162`）：

- `issueToken(taskId, expects)`：`secrets.token_urlsafe(32)` 随机签发，**每任务一个、重发即换旧的**（会话接管时轮换凭据）；
- `tokenTask(token)`：内存表反查；
- `revokeTask(taskId)`：任务关闭 / 会话线程退出时删内存条目；
- `revokeAll()`：进程退出全清（测试隔离用）。

三个寿命错配：

1. **web 重启 = 全部令牌阵亡**。node 上的 kimi 会话（携注入时的 MCP 配置：URL + 令牌）按设计跨 web 重启存活（session/load 续接）——续接后它的 `submit_result` 永远 401，直到该会话被重新创建。
2. **吊销态跟着进程死**。`revokeTask` 删的是内存条目；web 崩一次重启后，"已吊销"这个事实不存在了——虽然令牌也没了，但语义上吊销与失效被混为一谈。
3. **与平台既有惯例不一致**。sessiond 令牌（`config.getSessiondToken`）和 agent node 令牌（`config.getAgentNodeToken`）都已按 `_sharedToken` 落盘（`config.py` 的原子创建+重试读取惯例），只有 MCP 这一处是纯内存。

影响面：所有 `expects` 非空的任务（impl/verify 角色——即整个结构化交付 `submit_result` 流程）跨一次 web 重启即残废。今天线上五个任务 `expects` 全空所以未爆，但这是"没碰上"，不是"不会坏"。

## 2. 方案：确定性派生 + 状态校验（推荐）

不存令牌表，存**一个主密钥**；令牌是纯函数派生的：

```
master = _sharedToken(statePath('mcp_token_secret'))        # 落盘，原子创建，24B hex
token  = hmac_sha256(master, f"{taskId}\x1f{expects}\x1f{epoch}").hexdigest()
```

- **epoch**：挂在任务记录上的计数器（任务本就持久化于 `agent_tasks.json`，随任务store 原子落盘）。`issueToken` 语义改为"bump epoch 并派生"——**保留现有"重发即换旧令牌"的轮换语义**，零新增状态文件。
- **校验**（`tokenTask`）：对任务 store 里所有 `expects` 非空的任务，用其当前 epoch 逐个重算比对（`hmac.compare_digest`）。几百个任务 × 一次 sha256 是微秒级，MCP 调用本身是稀有操作，不做索引。
- **吊销**：两种，都落盘——
  1. **状态吊销**（主路径）：任务不存在或已终态（closed/cancelled）→ 拒。这正是 `revokeTask` 现有触发条件（"任务关闭 / 会话线程退出"）的诚实实现，web 崩了重启也不丢吊销态；
  2. **主动吊销**（保留 API）：`revokeTask(taskId)` = bump 该任务 epoch，旧令牌立即作废，无需等状态变迁。
- **全部作废**（`revokeAll`，测试隔离）：删主密钥文件，下次使用按 `_sharedToken` 惯例原子重建——等价于主密钥轮换，是所有令牌的总开关。

### 为什么不是"把 map 落盘"

| | 落盘 map | 确定性派生（本方案） |
|---|---|---|
| 重启存活 | 要（文件与内存双份同步、原子写、损坏恢复） | 天然（无状态可丢） |
| 吊销语义 | 删条目，崩溃可能丢吊销记录 | 状态检查 + epoch，崩溃不丢 |
| 轮换 | 天然 | epoch bump，一行 |
| 新增状态 | 一张会随任务增长的表 | 一个 24B 主密钥 + 任务记录上一个整数 |
| 泄漏应急 | 逐条删 | 轮换主密钥，一键全废 |

## 3. 兼容与迁移

- **注入点不变**：`mcpServersFor(task)` 照旧在会话创建/resume 时注入（URL + 头），只是令牌从"查表"变"派生"。hub 与 node 的 HTTP 面零改动。
- **升级是一次性断奶**：部署时刻 web 重启，内存旧令牌最后一次阵亡（与今天同构）；此后任何 web 重启都不再杀令牌。活着的老会话在下一次 resume 时重新注入新令牌即可续上。
- **API 兼容**：`issueToken`/`tokenTask`/`revokeTask`/`revokeAll` 四个函数签名与调用方全部不变，内部换实现——调用方（会话注入、MCP 端点、任务关闭路径）零改动。

## 4. 相关发现（实施前必须验证）

1. **远端执行点的 MCP 可达性（未核实，可能是更大的坑）**：`hubMcpUrl` 对远端 node 用 `lanAddress` 推导（线上配的是 `10.126.126.2`），而 ai-xmyz 在 `10.110.13.79`——不同网段。node 的 SSH 隧道是 **web→box** 方向，而 MCP 流量是 **box 的 kimi 进程→web**，反的。若不可达，远端 `expects` 任务从一开始就拿不到 MCP（静默退化到技能包退路，`hubMcpUrl` 注释里写的"远端执行点改走技能包 result 子命令"）。本方案只修"寿命"，不修"可达"；可达性要单独验证，必要时给 node 侧做 MCP 本地 shim 经现有隧道转发。
2. **同类问题排查结论（已核实）**：sessiond 令牌、node 令牌均已落盘；浏览器会话 secret 由密码启动期派生是 `deployment.md` 文档化行为（重新登录可接受，不动）；`config.json` 里的决策 API key 等本来就是配置态。**内存态令牌仅此一处。**

## 5. 落地清单

- `modules/task_result_mcp.py`：删 `_tokens`/`_byTask`/`_tokensLock`；`issueToken` → bump epoch + 派生；`tokenTask` → 重算比对 + 状态检查；`revokeTask` → bump epoch；`revokeAll` → 轮换主密钥。主密钥读取走 `config._sharedToken`（或在其上加一个 `getMcpTokenSecret()` 包装，与 `getSessiondToken`/`getAgentNodeToken` 并列）。
- `modules/task_result.py` / 任务关闭路径：确认 `revokeTask` 调用点语义不变（关闭即 bump，双保险）。
- 测试（扩 `tests/test_task_result_mcp.py`）：
  1. 确定性——同输入同令牌；
  2. **重启模拟**——清空模块内存态后，旧令牌仍能通过校验（本方案的核心用例）；
  3. epoch bump 后旧令牌拒、新令牌过；
  4. 主密钥轮换后全拒；
  5. 终态任务拒（状态吊销）。
- 文档：`agent-api.md` 的 MCP 段补一句令牌生命周期说明；`ops.md` 无需改（无新运维动作）。

## 6. 与 node 多进程化构思的关系

两稿独立，可分别落地：本稿修"令牌寿命"，`node-process-split.md` 修"会话寿命"。
但有个交集值得记一笔：拆 front/worker 后，MCP 面在 front（无会话态）——本稿的确定性派生恰好是 front 无状态化的又一块拼图。

---

*附：本稿事实均来自 2026-11-17 当日代码阅读（config.py `_sharedToken`、task_result_mcp.py:125-262）与线上配置核查。*
