# 构思：sessiond front / session broker 拆分

> 状态：已实施（2026-12-20，front/broker 拆分）
> 目标：重启 sessiond front 后，本机终端与 SSH 会话继续存活，浏览器重连同一 session id 并可回放输出。
> 非目标：broker 崩溃/整机重启后的会话恢复；远程 tmux 集成；每会话 worker 隔离（后续可选）。

## 0. 一句话方案

把现在的 sessiond 拆成两个进程：

- **sessiond front**：只做认证、HTTP/WS 代理和健康检查，不持有会话。
- **session broker**：真正持有 ConPTY、SSH channel、会话注册表、输出队列和回放缓冲。

这样重启 sessiond front 只是重启代理层，会话仍活在 broker 里。项目已有的 agent node front/worker 拆分是直接先例。

## 1. 为什么现在重启 sessiond 会丢会话

当前 `sessiond.py` 一个进程同时承担：

- WebSocket 接入与代理；
- `TermSession` / `SessionRegistry`；
- ConPTY 或 SSH backend；
- reader / reaper 线程；
- 输出队列与 replay buffer。

这些对象都只存在于进程内存。sessiond 一退，ConPTY 句柄和 SSH channel 随进程结束，watchdog 只能拉起一个空注册表。

因此，**只把会话列表或历史输出落盘无法恢复活会话**。必须让一个独立进程继续持有 backend。

## 2. 目标与边界

### 2.1 目标

1. 重启 locald front：本机终端会话不断，SSH 不受影响。
2. 重启 sshd front：SSH 会话不断，本机终端不受影响。
3. 浏览器重连后仍是同一 session id，输出从 broker 的回放水位继续。
4. web 对外的 `/api/terminal/*`、`/api/ssh/*`、`/sessions`、`/disconnect` 路径与帧协议保持不变。
5. 单附着、抢占、resize、关闭、空闲回收等现有语义不变。
6. broker 与 front 独立健康检查、独立重启、独立日志。

### 2.2 非目标

1. broker 进程崩溃后恢复活会话。
2. Windows 注销登录、关机、整机重启后恢复本机 ConPTY 会话。
3. SSH 远端主机重启后恢复原 channel。
4. 在 Windows 上引入 tmux/screen。
5. broker 代码热升级零死亡（需要进一步做每会话 worker）。

## 3. 推荐架构

```text
浏览器
  │ WS / HTTP
  ▼
web 6789（认证、UI、反向代理）
  │
  ├──────────────┐
  ▼              ▼
locald front   sshd front
6791           6792
  │ 回环 TCP     │ 回环 TCP
  ▼              ▼
local broker   ssh broker
127.0.0.1:随机  127.0.0.1:随机
  │              │
  ├─ ConPTY      └─ paramiko SSH channel
  ├─ TermSession
  ├─ registry
  ├─ reader/reaper
  └─ replay buffer
```

### 3.1 为什么 local / ssh 分开

- 保留现有隔离性：local broker 重启不影响 SSH，ssh broker 重启不影响本机终端。
- ConPTY 与 SSH 的后端生命周期、依赖和故障模型不同。
- 与当前 `sessiond.py local|ssh` 的双进程模式一致，迁移成本低。

### 3.2 为什么 front 只做代理

front 不持有任何会话对象后，重启 front 不会杀会话。front 的职责只剩：

- 校验 web 侧 `X-Sessiond-Token`；
- 找到 broker 的端口；
- 把 HTTP/WS 请求原样转发给 broker；
- 返回 broker 健康状态。

会话创建、附着、回放、抢占、resize、关闭全部在 broker 内完成。

## 4. 进程与发现

### 4.1 broker 进程

建议入口：`session_broker.py local|ssh`。

- 绑定 `127.0.0.1:0`，使用随机端口。
- 启动后原子写端口文件：

```json
{
  "kind": "local",
  "port": 12345,
  "pid": 6789,
  "proto": 1,
  "caps": ["replay", "preempt", "resize"],
  "startedAt": 1790000000000,
  "codeStamp": "sha1:xxxxxxxx"
}
```

- 端口文件位置：`%APPDATA%\<stateDir>\sessiond-brokers\<kind>.port`。
- broker 令牌文件：`%APPDATA%\<stateDir>\sessiond_broker_token_local|ssh`，权限 600，随机生成，绝不进进程参数或日志。
- broker 只监听回环；front 使用独立 broker 令牌认证。

### 4.2 front 进程

现有 `sessiond.py local|ssh` 保留为 front：

1. 读取 broker 端口文件；
2. 探活 `GET http://127.0.0.1:<port>/health`；
3. 端口文件过期或 broker 不可达时，front 返回 503，不自行创建第二份 broker；
4. broker 生命周期由启动脚本和 watchdog 管理。

front 不 import `termcore`、`terminal`、`ssh` 等会话实现模块。

### 4.3 启动顺序

`start-hidden.vbs` 统一启动：

1. local broker；
2. ssh broker；
3. locald front（6791）；
4. sshd front（6792）；
5. watchdog；
6. web。

watchdog 每 30 秒分别检查 broker 与 front；连续 2 次失败时只重启对应进程，不按名字批量杀进程。

## 5. 对外协议兼容

web 与浏览器看到的路径不变：

| 浏览器路径 | front 路径 | broker 路径 |
|---|---|---|
| `/api/terminal/ws` | `/ws/terminal` | `/ws/terminal` |
| `/terminal/api/ws` | 同上 | 同上 |
| `/api/terminal/sessions` | `/sessions` | `/sessions` |
| `/api/ssh/ws` | `/ws/ssh` | `/ws/ssh` |
| `/api/ssh/sessions` | `/sessions` | `/sessions` |
| `/api/ssh/disconnect` | `/disconnect` | `/disconnect` |

front 对 web 的认证、帧协议和响应形状保持现状；broker 内部协议可以与当前 sessiond API 同构，减少 front 代理逻辑。

建议在 `modules/internal_api.py` 增加：

- `brokerBase(kind)`；
- `brokerToken(kind)`；
- `brokerHeaders(kind)`；
- `brokerHealth(kind)`；
- `brokerWsUrl(kind, query)`。

原有 `base/token/headers/health/services` 继续表示 web ↔ front 的契约。

## 6. 会话生命周期

### 6.1 创建与附着

1. 浏览器连接 web；
2. web 代理到 front；
3. front 连接 broker 的 WS；
4. broker 创建或复用 `TermSession`；
5. broker 内 `wsproto.attachAndPump` 完成附着、回放和输入输出。

`TermSession`、backend、reader/reaper、outQueue、replayBuf 全部归 broker。

### 6.2 front 重启

1. front 进程退出，浏览器 WS 断开；
2. broker 侧对应 WS 关闭，`detach` 清除附着关系；
3. ConPTY/SSH backend 和 reader 线程继续运行；
4. 浏览器重连新 front；
5. 新 front 连接同一 broker；
6. broker 返回同一 session id，并从 replay buffer 补输出。

这是本方案的核心收益。

### 6.3 broker 重启

broker 进程退出即会话丢失。watchdog 拉起空 broker，front 恢复在线，但旧 session id 不再存在。该行为必须在 UI/文档中明确，不能伪装成恢复。

### 6.4 抢占与陈旧附着

当前 `wsproto` 的单附着/preempt 逻辑保留在 broker。front 崩溃时 TCP/WS 关闭会被 broker 感知；若出现陈旧 front 连接，由 broker 的 attach lease/preempt 统一处理，front 不持有会话锁。

## 7. 模块改造清单

| 文件 | 改造 |
|---|---|
| `sessiond.py` | 退化为 front；删除 termcore/terminal/ssh 装配，只保留认证、broker 发现、HTTP/WS 代理 |
| `modules/termcore.py` | `TermSession`、registry、reader/reaper、replay/outQueue 迁入 broker 进程；模块本身可保留共享代码 |
| `modules/wsproto.py` | 继续在 broker 内运行；front 只透传帧 |
| `modules/terminal.py` / `ssh.py` / `ssh_terminal.py` | 由 broker 装配；front 不再 import |
| `modules/internal_api.py` | 增加 broker 发现/令牌/健康/WS URL；保留 front 契约 |
| 新增 `session_broker.py` | broker 入口、HTTP/WS 服务、端口文件、令牌、健康检查 |
| 新增启动脚本 | local/ssh broker 自启；front 脚本保持不变或只调整启动顺序 |
| `watchdog.py` | 增加 broker 健康检查与拉起 |
| `deploy.ps1` | 同步 broker 文件；部署时先确保 broker 存在，再重启 front |
| `docs/sessiond.md` | 更新架构、重启矩阵、升级说明 |
| `docs/deployment.md` | 增加 broker 运维说明 |

## 8. 失败矩阵

| 事件 | 本机终端 | SSH | 说明 |
|---|---|---|---|
| 重启 web | 存活 | 存活 | 现状 |
| 重启 locald front | 存活 | 存活 | 新能力 |
| 重启 sshd front | 存活 | 存活 | 新能力 |
| 重启 local broker | 丢失 | 存活 | broker 是会话生命域 |
| 重启 ssh broker | 存活 | 丢失 | broker 是会话生命域 |
| broker 崩溃 | 丢失 | 存活 | 无自动恢复 |
| Windows 注销/关机/重启 | 丢失 | 丢失 | ConPTY 与进程生命周期限制 |
| SSH 远端主机断网 | 存活 | 对应 SSH 会话断 | 其它会话不受影响 |

## 9. 安全与可观测

- broker 只绑定 `127.0.0.1`，随机端口降低暴露面。
- web ↔ front 继续使用现有 `sessiond_token_local|ssh`。
- front ↔ broker 使用独立 broker 令牌，权限 600。
- 令牌不进命令行、URL、日志、错误响应。
- broker 日志独立：`session-broker-local.log` / `session-broker-ssh.log`。
- `/health` 返回 `kind/pid/proto/caps/sessions/uptime`，供 watchdog 和排障使用。
- 端口文件写临时文件后原子 rename；stale 文件由健康检查判定。

## 10. 升级与回滚

### 10.1 首次上线

首次切换需要维护窗口：旧 front 仍持有现存会话，无法把活会话迁移到新 broker。步骤：

1. 停止旧 locald/sshd front（现存会话会断）；
2. 启动新 broker；
3. 启动新 front；
4. 验证 web 代理与新建会话。

### 10.2 后续 front 升级

只重启 front，broker 不动，会话存活。

### 10.3 broker 升级

仍需重启 broker，会话会断。若未来要求 broker 升级也零死亡，需要再做“每会话 worker”：broker front 只持注册表，每个会话一个 worker，旧 worker lazy drain。这是后续独立课题，不在本期范围。

### 10.4 回滚

回滚到旧 sessiond 需要停止 front 与 broker，旧会话无法自动迁回。首次切换前应备份代码并安排维护窗口；上线后 front 升级可独立回滚。

## 11. 测试与验收

### 11.1 单元测试

- broker 端口文件解析、令牌加载、stale 检测；
- front 对 fake broker 的 HTTP/WS 代理；
- broker 会话创建、列表、关闭、disconnect；
- 现有 `wsproto` 回放/抢占/resize 测试继续通过。

### 11.2 集成测试

使用独立 stateDir 与备用端口，禁止触碰生产 6791/6792：

1. 启动 local broker + locald front；
2. 新建终端，持续输出 TICK；
3. 重启 front；
4. 重连，断言同一 session id、TICK 继续、replay 正确；
5. SSH 使用现有 `fakessh_server.py` 重复同一流程；
6. 重启 web，会话仍活；
7. 重启 broker，明确断言会话丢失且前端可恢复在线；
8. 陈旧端口文件、重复 broker、令牌错误 403、front 不可达 503；
9. 单附着/抢占、resize、关闭、空闲回收无回归。

### 11.3 验收标准

- 重启 locald front：本机终端 session id 不变，输出连续。
- 重启 sshd front：SSH session id 不变，输出连续。
- web 对外路径与帧协议不变。
- broker 重启行为有明确文档与 UI/API 提示。
- 全量测试、结构门禁、前端门禁通过。

## 12. 建议工作项拆分

1. **local broker + front 代理**：先完成 ConPTY 会话的 front/broker 拆分与重启验证。
2. **SSH broker + front 代理**：复用同一框架，完成 SSH channel 托管与重启验证。
3. **启动/看门狗/协议/文档/验收**：补齐自启、健康检查、令牌、回放/抢占回归、上线与回滚手册。

按本项目工作项速度，前三项约 **2–4 天**。若后续加入每会话 worker 或远端 tmux，需要另立批次。

## 13. 待拍板项

1. 采用 local/ssh 两个 broker，而非统一 broker。
2. broker 使用回环 TCP 随机端口 + 端口文件，不先做 Windows named pipe。
3. front 不自行拉起 broker，由启动脚本/watchdog 负责。
4. 首次切换接受一次维护窗口，不迁移旧活会话。
5. 本期只保证 front 重启会话存活；broker 崩溃/整机重启仍丢会话。
