# Agent Node — 远端智能体节点

在任意 Linux/macOS/Windows 主机上托管 `kimi acp` 会话并暴露 HTTP API，
让 Deskport（或其他调用方）把任务派到远端执行。纯标准库，零第三方依赖。

**Python ≥ 3.11**（模型自动发现依赖 tomllib）；入口有版本守卫，老解释器
会拒绝启动。建议用 uv：`uv python install 3.13` 后以 `uv python find 3.13`
给出的解释器路径启动。

## 架构：front + per-session worker（批次 NODE-SPLIT）

```
hub ──HTTP(令牌)──► front（agent_node.py 默认模式：HTTP 面 + 注册表 + worker 管理）
                        │ 回环 HTTP（<data>/workers/<sid>.port 定位）
                        ├─ worker × N（一会话一进程，持有 kimi acp 子进程）
                        └─ worker × N …
```

- **front 无会话态**：重启不杀 worker（detached 进程）——hub/web 重启不断
  事件水位，node 上的在途会话全活；`/health` 额外回报 `workers` 汇总
  （total/alive/codeStamps，可观测升级 drain 进度）。
- **worker 一会话一进程**：崩溃只死该任务的一轮（hub 侧 L3 续接接管）；
  空闲 45 分钟自退；SIGTERM clean shutdown。
- **对 hub 的 HTTP 面与拆分前逐字节一致**（路径/方法/状态码/SSE 帧），
  hub 零改动；本地 node、SSH 隧道后的远程 node、联邦成员的 node 跑同一份
  代码（节点等价，设计见 `docs/plan/node-process-split.md`）。

文件分工（共 8 个 py，拷贝整个目录即跑）：

| 文件 | 职责 |
|---|---|
| `agent_node.py` | 入口：front（默认）/ `--worker`（内部）双模式，令牌链 |
| `node_front.py` | front：会话注册表（sessions.json）+ worker spawn/探活/清理 |
| `front_http.py` | front：HTTP 路由/认证/代理/SSE 行泵 |
| `worker_main.py` | worker：端口文件、就绪协议、空闲自退、clean shutdown |
| `acp_session.py` | ACP 会话托管核心（kimi 管道/turn/ring/权限闸门），worker 持有 |
| `model_probe.py` / `node_platform.py` / `permission_paths.py` | 探测 / 平台自报 / 权限路径 |

## 部署

```bash
# 1. 目标机需已安装并登录 kimi CLI（kimi --version 可用）
# 2. 拷贝本目录（agent_node/）到目标机任意目录
# 3. 建令牌文件（R4-6：令牌绝不进进程参数；也可用环境变量 AGENT_NODE_TOKEN）
echo -n "<令牌>" > ~/.deskport-agent-node/token && chmod 600 ~/.deskport-agent-node/token
# 4. 启动（默认即 front 模式；worker 由 front 按需拉起，无需手动管）
python3.11 agent_node.py --port 8622 --token-file ~/.deskport-agent-node/token \
  --kimi ~/.kimi-code/bin/kimi
```

- 会话存档写在 `<data>/sessions.json`（`--data`，缺省 `~/.deskport-agent-node`）；
  worker 的运行态在 `<data>/workers/`（port/spec 文件，front 重启后据此贴回）。
- 日志自管（建议重定向）；front 的 SIGTERM 只退出自己，不牵连 worker。

## 升级（无损语义）

**升级 front 代码（常规路径，秒级、不掉会话）**：拷贝新代码 → 显式 PID 重启
front（`pgrep -f 'agent_node.py --port'` 拿 PID 再 kill；勿用 pkill 模糊匹配，
pgrep 自身也会匹配到 bash 包装壳，要确认拿到的是 python 进程）→

两个 2026-11-17 割接实证的坑：① ai-xmyz 上有两个令牌文件——部署目录的
`~/deskport-agent-node/token`（历史遗留，值与 hub 配置不同）和
`~/.deskport-agent-node/token`（hub 的 `config.getAgentNodeToken` 读这个，
现役 node 也用这个）；重启命令用错文件 hub 会 401（任务报「远端会话创建
失败(401)」）。② node 重启后 hub 内存里持旧 node_sid 的客户端会 prompt 到
已归档 husk 吃到 409「会话已归档」；旧 SSE client 收到 404/409 会停止重连。
续接/重建 client 走全新 create（带 `sessionId`）：只 `session/load` 当前
会话，不再 fork 副本（反馈 3e620007：旧实现沿首次接手的 fork=True，每次
重启/自动接续都复制一份会话；首次接手 `kimiSessionId` 仍默认 fork 一次）。
`/health` 的 `workers.codeStamps` 旧戳随旧 worker 跑完自然归零。

**想让在途会话立刻用上新 worker 代码（停车回收，分钟级）**：

1. 把目标任务切 `default` 模式（审批漏斗），等它撞 ask 规则挂起审批——
   或直接 cancel 当前轮；`auto`/`yolo` 模式先 cancel 再切（运行中切模式 409）；
2. 确认无执行（任务卡有挂起审批或 `waiting`）；
3. 停该 worker：`DELETE /api/sessions/<sid>`（或整 front 重启，worker 全退）；
4. resume：hub 侧发任意消息 → 新 worker（新代码）+ session/load 当前会话
   （不 fork）→ 会话从持久化对话续上（旧审批在 load 回放中自动取消）。

**升级 kimi CLI 二进制**：同停车回收——运行中的 kimi 子进程随旧 worker 退出，
新会话用新二进制；不需要专门挑窗口。

## Deskport 侧接入

`config.json`：

```json
"agentNodes": [
  {"name": "ai-xmyz", "url": "http://127.0.0.1:8622",
   "token": "<TOKEN>", "via": "<SSH主机id>", "remote": "127.0.0.1:8622"}
],
"localAgentNodePort": 8622
```

- 直连可达时省略 `via`/`remote`。
- node 端口被防火墙过滤时填 `via`（SSH 主机 id 或名称）：Deskport 经 SSH
  direct-tcpip 隧道转发 HTTP，token 照常生效，无需改防火墙。
- `localAgentNodePort`：本机 agent node 端口（>0 启用）。启用后 engine=acp
  的任务也由本机 node 托管——web 重启任务无感存活；置 0 回退 web 内托管。
- Windows 本机部署：仓库根的 `start-agentnode.vbs` + watchdog（`anode` 检查项，
  盯 front）负责常驻与自愈。

## 开机自启（Linux 无 sudo 时）

追加到用户 crontab（`crontab -e`）——注意解释器必须 ≥3.11、令牌走 token-file
（历史事故：3.10 解释器 + 明文 `--token` 的组合让自启从未真正成功过）：

```
@reboot sleep 10 && cd <部署目录> && <Python≥3.11 的绝对路径> agent_node.py \
  --port 8622 --token-file ~/.deskport-agent-node/token \
  --kimi /home/<user>/.kimi-code/bin/kimi >> <部署目录>/node.log 2>&1
```

SSH 远程拉起时用 `setsid`，避免会话退出连带杀掉进程。

## API 一览（除 /health 外均需 X-Agent-Token）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /health | 健康检查（免认证）；含 `models`/`defaultModel`/`modelStatus`/`usableModels`/`workers`；`modelStatus` 条目带 `reason=timeout|unavailable|ok` |
| POST | /api/probe-models | 手动触发模型探测 `{models?: [...], timeout?: 5–600}`（缺省=全部声明模型、30s），后台 ≤2 并发；明确失败缓存 24h，超时缓存 60s，响应回显 `timeoutSec` |
| GET | /api/sessions | 会话列表（含归档） |
| POST | /api/sessions | 建会话 `{cwd, mode, sessionId?, kimiSessionId?, fork?, mcpServers?}` |
| POST | /api/exec | 单发命令 `{command, cwd?, timeoutSec?: 1–600}`；超时杀进程组，stdout/stderr 各截断到 2MiB |
| GET | /api/sessions/<sid> | 会话元信息 |
| POST | /api/sessions/<sid>/prompt | 派活 `{text}`，202 受理 |
| GET | /api/sessions/<sid>/events?since=N | 增量事件快照（一次性返回） |
| GET | /api/sessions/<sid>/events/stream?since=N | SSE 长连接推送（25s 心跳，断开以 since 续传） |
| POST | /api/sessions/<sid>/permission | 权限决策 `{requestId, optionId}` |
| POST | /api/sessions/<sid>/mode | 切换批准模式 `{mode}` |
| POST | /api/sessions/<sid>/cancel | 中断当前回合 |
| DELETE | /api/sessions/<sid> | 关闭并移除会话（停 worker） |

SSE 流格式：`data: {事件json}` 逐条推送；`: keepalive` 心跳行；
`event: end` 表示进程已退出且事件推完（客户端可停止重连）。

`POST /api/exec` 使用现有 `X-Agent-Token`，无需新令牌；`command` 必填，
`cwd` 缺省为节点用户主目录且必须已存在，`timeoutSec` 缺省 30。stdin 即时 EOF。
响应含 `exit`、`timedOut`、`reason`、`out`、`err`、`durationMs`、`timeoutSec`、
`pid`，另以 `outTruncated`/`errTruncated` 标记 2MiB 截断。超时时 `exit:null`、
`reason:"timeout"`，POSIX 杀整个进程组（TERM 后 KILL），Windows 按根 PID 杀进程树。
未认证 401、参数或 cwd 不合法 400。成员 Deskport 可用
`POST /api/agent/nodes/<name>/exec` 按自己的 `agentNodes[]` 代理此端点，Hub 则用
`POST /api/agent/ssh/exec {"node":"XMU/codexmu","command":"hostname"}`。

语义要点：

- 事件 seq 单调递增，`replay: true` 标记 resume 重放的历史，调用方可跳过展示。
- 同一 kimiSessionId 重复建会话时复用存活 worker（多端接手同一会话）。
- 空闲 45 分钟 worker 自退；kimiSessionId 已存档，随时可 resume 接续上下文。
- **fork 语义**：`sessionId` = 续接当前会话，只 `session/load`、永不 fork
  （同请求里的 `kimiSessionId`/`fork` 不生效）；`kimiSessionId`（无 `sessionId`）
  = 首次接手，`fork` 省略默认 true（fork 一次副本），`fork:false` 直接 load
  原会话（被占用报 in-use）。`POST /api/sessions` 只带 `sessionId` 时 `fork`
  默认 false；显式 `fork:true` 也只在无 `sessionId` 的接手路径生效。
- **超时**：worker 就绪总预算 `CREATE_LOAD_TIMEOUT_SEC = 240s`，覆盖内部
  `session/load` 90s + `kimi fork` 120s + `initialize` 20s 并留余量；外层
  不再先杀合法加载。报错区分 `会话加载超时`（90s）、`会话被占用（in use）`
  与 `worker 就绪超时`（240s）；fork 路径失败不再提示「请改用 fork 接手」。
- **失败副本**：kimi CLI 无删除会话命令，节点不会碰原会话；fork 成功后若
  worker 失败/被杀，front 把残留副本 id 打日志（`[agent-node] WARN 创建失败
  残留 fork 会话 ...`）并记入 `<data>/residual_forks.json`，同一原会话重试时
  直接复用该副本（不叠加副本），成功接手后清登记。
- 权限请求挂起不限时（由 Deskport 端按任务超时决断）；worker 被停时未决决策
  按拒绝释放。
- 协议实现与 Deskport 内置客户端（KimiAcp）由 `tests/test_acp_parity.py`
  对拍测试保证语义一致；拆分行为（front/worker）见 `tests/test_node_split.py`
  与 `tests/test_node_front_http.py`。

## Codex 引擎（2027-01-02）
会话创建可传 `engine: "codex"`（默认 kimi）：worker 以 `codex_session.CodexSession`
托管 `codex app-server`（官方 app-server 协议），与 AcpSession 同契约
（ring 事件/permission_request/turn_end/meta），model/effort 透传
（如 gpt-6.2-sol + medium），mode=auto 对应 danger-full-access+never，
其余 workspace-write+on-request 走 Deskport 审批。codex 版本锁定
0.180.0 不符 fail-closed，experimentalApi=false，独立 CODEX_HOME 经
环境变量 CODEX_WORKER_HOME。resume 传 thread id 于 kimiSessionId 字段。
