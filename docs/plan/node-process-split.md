# 构思：agent node 多进程化——front + per-session worker

> 状态：**已实施**（批次 NODE-SPLIT，2026-11-17 落地合并；运维正文并入
> `agent_node/README.md` 与 `docs/deployment.md`「agent node（front/worker）」一节）。
> 本文按 plan/ 惯例留存为设计稿。落盘日期：2026-11-17
> 触发事实：2026-11-17 上线事故复盘——远程 node 因"升级=杀全会话"已落后 main 两个提交
> （B3 `27a9765`、G1 `4134a8f`）数日不敢动；本地 node 单进程同样意味着任何 node 代码发布
> 都会团灭全部在途轮次。
> 文中"已核实"指对照过当前代码/线上实况，"未核实"指推断，实施前要验证。

---

## 0. 目标与衡量标准

**把"代码的生命周期"和"会话的生命周期"拆开。** 衡量标准只有一条：

- 发一次 node 新代码，**在途轮次的死亡数 = 0**；
- 一个会话出问题（卡死/泄漏/猝死），**影响面 = 它自己**。

不达到这两条的设计，本稿不做。

思想来源不是新发明：**sessiond.md 已经把终端/SSH 会话从 web 里分出去了**
（"重启 web 不再影响正在跑的 pty / SSH channel"），principles.md 第 9 条写明
"web 重启不丢会话；守护重启只影响自己"。agent node 是最后一块
**重启代码 = 杀死工作**的部件。本稿是把同一思想应用到 agent 会话上。

## 1. 现状与问题（已核实）

```
agent_node.py（单进程，stdlib only）
├── HTTP API + 令牌认证 + 路由（node_api.py）
├── SessionManager：N 个 AcpSession（全在内存）
│   └── 每个会话 → 1 个 kimi acp 子进程（stdio JSON-RPC）
├── 每会话 ring buffer（事件回放水位）
├── 空闲回收（reapIdle）、模型探测（model_probe.py）
└── sessions.json 持久化
```

单进程 = 单重启域，四个实测后果：

| # | 后果 | 今天的实证 |
|---|---|---|
| 1 | **升级必须杀人** | 远程 node 落后两个提交不敢升——重启=5 个活跃会话的 kimi 子进程全灭 |
| 2 | **部署=全断** | node 代码发布（如 G1/B3）从未在远程落地过；每次都想等"没任务的时候"，而节点永远有任务 |
| 3 | **单点传染** | 一个会话堵死是全进程级：FIX-3 的 kimi 子进程堵在权限等待（`_handlePermission` 无限等）只是没炸；ring 泄漏/卡死会拖垮所有会话 |
| 4 | **事件水位断裂** | node 重启 → ring 清空、seq 归零；web 侧按 `since=` 补差出现空洞，回放连续性依赖 attachSeq 兜底 |

补充事实：node 不在 deploy.ps1 的重启清单里（deploy 只重启 web/locald/sshd/看门狗），
所以 node 代码升级今天是**纯手工、全暂停**操作——这正是它一直拖着的制度原因。

## 2. 目标与非目标

**目标**

1. 重启域拆分：front（代码面）与 worker（会话面）独立生死。
2. 发新代码零在途死亡（lazy drain：旧 worker 跑完自然退，新代码只对新会话生效）。
3. 单会话故障隔离；worker 猝死只死一个任务的一轮（hub 侧 L3 续接现有机制接管）。
4. **hub 零改动**：node 对外的 HTTP 面一个字节不变（见 §9 兼容性）。
5. 保持 node 的立身之本：零第三方依赖、拷目录即跑、**平台无关**——
   supervisor 机制（systemd/cron/看门狗）不进入 node 代码，只负责起那个小 front。

**目标补充（2026-11-17 增补）**：worker 代码/kimi 二进制的主动升级用**停车回收协议**兜底——
lazy drain 管"空闲自然退"（零打扰），停车回收管"想立刻升级的会话"（分钟级、上下文不丢）。
双轨合并后，**任何一种 node 代码发布都不再需要杀会话或等窗口**（详见 §7.1）。

**非目标**

- 不解决整机重启：box 重启照样全断（kimi 子进程是进程，救不回来）；外部 boot hook 起 front 即可，且因 front 无会话态，重启后会话按现有 husk/resume 语义自然恢复。
- 不解决 kimi 二进制热升级：同一 lazy drain 语义自然覆盖（旧 kimi 进程跑完旧会话）。
- 不做 worker 间会话迁移/均衡：会话不搬家，死了就 resume。

## 3. 架构

```
hub(web) ──HTTP(令牌)──► node_front.py ──回环 HTTP──► node_worker.py × N
                              │                          └── kimi acp 子进程
                              └── sessions.json 注册表（sid ↔ worker 端点）
```

| 职责 | front | worker（每会话一个） |
|---|---|---|
| HTTP 面 / 令牌认证 / 路由 | ✓ | （仅回环，不认证） |
| 会话注册表、持久化 | ✓ | |
| kimi 子进程、turn queue、ring、权限闸门、stderr | | ✓（`acp_session.py` 几乎原样搬） |
| 空闲自退（替代 reapIdle） | | ✓ |
| 模型探测 `/api/probe-models`、kimi 会话列举 `/api/kimi-sessions` | ✓ | |
| 转发（普通请求 + SSE 行泵） | ✓ | |

模块映射（现有文件 → 归属）：

- `agent_node.py` → 拆为两个入口模式：`agent_node.py front` / `agent_node.py --worker`（仍是一个目录一批文件，拷目录即跑不变）。
- `node_api.py` 的 Handler/auth/routing → front；`SessionManager` 退化为**注册表**（只存元信息，不再持有 AcpSession 对象）。
- `acp_session.py` → worker 主体（kimi 管道、`_turnLoop`、ring、`_handlePermission`、`_readStderr` 原样）。
- `model_probe.py` → front（无会话态；若日后探测变重再拆）。

## 4. 通信与发现（平台无关，纯 stdlib）

- **回环 TCP**：worker 绑 `127.0.0.1:0`（随机端口）。不选 AF_UNIX——Windows 老版本受限，而本地 node 就跑在 Windows。
- **发现**：worker 起来后把端口写入 `<dataDir>/workers/<sid>.port`（含 pid、codeStamp=自身源码哈希、启动时间）。front 启动时扫描该目录，ping 通即复用活 worker，stale 条目清理。
- **转发**：front 对 hub 的每个请求按 sid 找到 worker 原样转发；**SSE 用行泵透传**（urllib 流式响应逐行写给客户端，心跳行原样穿过）——这是全案最大的一块工程量（见 §8）。
- **认证边界**：front 对 hub 校验 `X-Agent-Token`（现有 `hmac.compare_digest` 不动）；回环段不校验（127.0.0.1 + 随机端口 + 进程内派生）。
- **创建时序**：front spawn worker → 等 port 文件 + worker `/ready` 探活（沿用 `CREATE_LOAD_TIMEOUT_SEC` 预算）→ 就绪才向 hub 返回 sid；超时/失败则杀 worker 并透传错误（保持"会话加载超时"现有语义）。worker 把最后几行 stderr 落盘，front 失败时读取附言。

## 5. 状态与持久化

- `sessions.json`：现有字段全保留（sid/kimiSessionId/cwd/mode/model/createdAt/lastActive/running/dead/seq…），**新增 worker 定位**（端口或 port 文件路径、pid、codeStamp）。原子写逻辑不变。
- **ring buffer 归 worker**：front 重启不断水位——web 侧重连（`since=`）穿透新 front 直达同一 worker，顺带修掉现状后果 #4。
- 权限决策：`/permission` 由 front 转发给 worker，`submitDecision` 语义不变。
- resume/fork 流程（`forkKimiSession` + `session/load`）不变，只是发生在 worker 里。

## 6. 重启语义（核心收益）

| 事件 | 现在 | 拆后 |
|---|---|---|
| 发 node 新代码 | 全会话团灭 | front 热换（秒级 API 抖动）+ 旧 worker 跑完自然退，**在途零死亡** |
| front 崩溃/重启 | 全没 | 会话全活；新代码只对新会话生效 |
| 单个 worker 崩溃 | 全没 | 死一个任务的一轮；hub L3 走新 worker + session/load 续接 |
| **worker 代码/kimi 二进制升级（主动回收）** | 只能 lazy drain 干等，或杀会话 | **停车回收**（§7.1）：审批挂起→停 worker→resume 到新 worker，分钟级、上下文不丢 |
| 单会话卡死/泄漏 | 全进程风险 | 隔离在 worker 内 |
| 事件水位 | node 重启即断裂 | front 重启不断；仅 worker 轮换时按 resume 语义重对齐 |
| 远程 node 升级 | 手工+全暂停，拖着不做 | 拷目录 + 重启 front，一分钟完事 |

## 7. 生命周期

- **worker 诞生**：front 按需 spawn，**detached**（Windows `CREATE_NEW_PROCESS_GROUP` / POSIX `start_new_session=True`）——front 退出绝不能带走 worker，这是拆分的生命线。
- **worker 自退**：本会话空闲超过 `IDLE_KILL_SECONDS` 自行退出（替代 reapIdle，语义不变），退出前 SIGTERM → kimi 子进程 clean shutdown，清理自己的 port 文件。
- **worker 猝死**：front 探活（转发失败/心跳超时）标记 dead 并清理注册表；hub 侧任务照现行 L3 续接。
- **front 重启**：秒级；启动即贴回所有活 worker（§4 发现）；此后新会话才用新代码——**lazy drain 的"新"与"旧"由 worker 的 codeStamp 可观测**（§9）。

### 7.1 停车回收协议（park & recycle）——worker 升级的 graceful 路径

拆分解决"front 重启不杀 worker"，但 **worker 自己的代码升级、kimi 二进制升级仍必须杀 worker**——
kimi 子进程的 stdio 管道长在 worker 进程里，搬不走。lazy drain 的答案是"等会话自然结束"，
而对长寿命 agent 这会等到天荒地老。**停车回收**把"必须杀"变成可控操作：

1. **停车**：把会话开到人工漏斗里——`default` 模式下 agent 几分钟内必撞 ask 规则挂起审批
   （pendingPermission 可见）；`auto`/`yolo` 模式先 cancel 当前轮再切 `default`
   （运行中切模式会被 409 挡，这是现有约束）。急停版：直接 cancel 轮次，语义等价。
2. **确认静止**：任务卡有挂起审批、或 `status=waiting`；node 侧事件流停止推进。
3. **回收**：停该 worker（SIGTERM → clean shutdown，删 port/spec 文件）。停车点上没有
   在途工作——被中断的只是一个**阻塞中的轮次**，零执行损失。
4. **换码**：新 worker 脚本/kimi 二进制已在盘上（§9 部署流程同款）。
5. **resume**：hub 侧戳一下（发消息/主管巡检）→ 新 worker 按需拉起 → fork + session/load →
   会话从持久化对话续上。旧审批在 session/load 回放中被自动取消（node 现有行为），
   agent 看到的是"服务重启过，先查实况再跑"——与今天 FIX-3 实测路径完全相同。

**与 lazy drain 的关系**：双轨叠加——空闲会话自然 drain（零打扰），想立刻升级的会话
主动停车回收。runbook 按会话挑选，不再有"全量杀"或"无限等"两个极端。

**语义边界（诚实声明）**：停车回收保的是**对话上下文与磁盘产物**，不保被中断轮次的思路
（它本就没在执行，损失为 agent 重新规划的那几步）；整机重启仍然全断（kimi 子进程是进程），
那条路只有 resume 一条绳。

## 8. 难点与风险（说实话）

1. **SSE 隧道化**：front 给 hub 的 `/events/stream` 是长连接，必须行泵透传 + 断线语义（worker 侧断 → front 侧也断，让 hub 重连）。http.server + 线程写得动，但要认真处理半写死和背压。
2. **端口文件竞态/stale**：worker 退出要清自己的 port 文件（atexit + SIGTERM 双保险）；front 对 ping 不通的条目 prune。worker 端口复用导致的误贴靠 pid + 启动时间戳排除。
3. **多端接手同一会话**：worker 单主持有 turn queue，比现在"多 web 客户端抢同一 AcpSession"更干净，但要验证 hub 的 `BusyPromptMixin` 409 语义在跨进程后不变。
4. **front 成为新单点**：它极小、无会话态、秒级重启——但这不构成忽视的理由：本地由看门狗覆盖（anode 检查项改为盯 front）；远程一行 boot hook 起 front。**今天远程那条 `@reboot` cron 是三坏的**（python 3.10 < 要求的 3.11、令牌是 dev 的旧明文值、明文泄密），拆后它只需要起一个 front，正确性变成 trivial。
5. **协议版本**：HTTP 面不变则不必 bump；`/health` 只做**增量字段**（workers 汇总），老 hub 忽略未知字段——参考 sessiond 的 `hello caps` 兼容做法。
6. **进程数**：1 会话 1 进程；若将来单节点活跃会话上百，再考虑"空闲会话共享 worker"分组（本期不做，接口预留）。

## 9. 兼容性、观测与部署

**hub 零改动**：`modules/agent_nodes.py` 的 `nodeRequest`/`RemoteAcpClient`/`shutdownNodeSession` 全部走 HTTP 面，路径/方法/状态码不变，无需跟着升级。本地 node 与远程 node 同构切换，无协议断层。

**观测**（原则 10：每个服务有 health/version/diagnostics）：

- `/health` 增加 `workers: {total, alive, codeStamps: {<stamp>: n}}`——升级进度肉眼可见（旧 codeStamp 归零即 drain 完成）。
- front 日志：worker spawn / ready / exit / stale-prune / reap。
- worker 退出码与最后 stderr 落 `<dataDir>/workers/<sid>.log.tail`，失败排查有据。

**部署流程（lazy drain）**：

1. 拷新代码（front + worker 脚本，整目录替换，现有"拷目录即跑"不变）；
2. 重启 front（唯一被换的进程；本地走启动脚本/看门狗，远程 boot hook）；
3. 新会话 → 新 worker（新 codeStamp）；旧 worker 跑完自然退；
4. `/health` 的 codeStamps 旧戳归零 = 升级完成。**全程不需要挑时间、不需要杀会话。**

## 10. 取舍记录（为什么不做成别的样子）

| 方案 | 否决理由 |
|---|---|
| 只加 systemd/cron 守护（本次先提出的） | 只是给单进程配保姆，不拆重启域——升级照样团灭，今天的问题一个都没解决 |
| worker 用 fd/socket 传递承接前端连接 | 过度工程；随机端口 + port 文件发现已够，且跨平台更简单 |
| 会话管线放 front、worker 只做 kimi 管道代理 | front 变成有状态部件，等于单进程换层皮 |
| hub 通过 SSH 远程重启 node 作为主自愈 | 把 node 生死绑在 hub 上；hub 挂了一起瞎。留作可选告警通道，不作主路径 |
| 一期做空闲会话分组共享 worker | 活跃会话量级（个位数）远没到；预留接口，不提前复杂化 |

## 11. 迁移路径

- **Phase 1 拆分落地、行为等价**：先保正确性。回归清单：新建/列举/删除、prompt/cancel、权限批准与拒绝、SSE 补差与断线重连、空闲回收、session/load 接续与 fork 接管、加载超时。现有测试面（`tests/test_r47_remote_adopt.py` 等）+ 手工回归。
- **Phase 2 lazy drain 部署语义**：codeStamp 观测、文档（ops.md/deployment.md/agent-network.md 韧性一节）同步更新；远程 node 升级从"维护窗口"降级为"常规操作"。
- **Phase 3 本地同构 + 监督切换**：本地 node 换 front/worker；看门狗 anode 检查项改盯 front；dev/prod 双实例隔离验证。

**与现有文档的关系**：本稿是 sessiond.md（终端/SSH 分治）在 agent 会话上的对应篇；落地后正文并入 `docs/agent-node.md`，本稿按 plan/ 惯例留存。

## 12. 节点等价原则（适用边界）

本稿的拆分**不是"本地 node 专属优化"，而是 agent node 的统一架构**：

- **同一份代码**：`agent_node/` 目录原样拷贝到任何执行点——本机 node（Windows）、SSH 隧道后的远程 node（Linux）、联邦成员机器上的 node。代码内不存在"节点类型"分支（唯一的 `os.name` 差异是 detach 的 flag，属平台适配，不是节点特判）。
- **三条访问路径不变**：hub 访问 node 的三条路——本机回环、`via=<SSH主机>` 隧道、联邦成员 `_memberCall`——走同一 HTTP 面，拆分后逐字节兼容，三种路径零改动。
- **监督同构、机制按平台**：每个节点都需要"front 死了有人拉、开机有人起"——本地是看门狗 + `start-agentnode.vbs`，远程是一条 boot hook（cron/systemd），联邦成员跑同一份 web-platform 于是自带同一套看门狗。机制不同，角色同一，且都在 node 代码之外。
- **升级节奏可以不同，架构不分叉**：本地跟 deploy.ps1、远程走停车回收 runbook、联邦成员自行运维——但大家都是 front+worker，共享同一组重启语义（§6）与停车回收协议（§7.1）。
- **联邦成员自动覆盖**：成员跑的是同一 web-platform 代码，其本地 node 随成员自己的部署自然进入同一架构，本 hub 无需任何特例。

**违反这条原则的信号（review 对照）**：node 代码里出现本地路径/节点名/类型判断；某类节点只能用部分功能；hub 为某类节点写专用分支。

---

*附：本稿所有"已核实"事实来自 2026-11-17 事故当日的代码与线上实况（node 进程时长、会话清单、deploy.ps1 全流程阅读、两条坏 cron 的实证）。实施前需重新核对一遍行号与常量。*
