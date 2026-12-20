# 会话守护进程（front / broker 分治）

解决“重启 web 就丢掉终端和 SSH”的问题：会话从 web 进程拆出，再由 sessiond front 与 session broker 分层托管。重启 web 或 sessiond front 都不再影响正在跑的 pty / SSH channel。

## 一、架构

```text
浏览器 ──WS──> web(6789, 认证/UI/文件/控制台)
                 │
                 ├──代理──> locald front(127.0.0.1:6791) ──回环 TCP──> local broker
                 └──代理──> sshd front (127.0.0.1:6792) ──回环 TCP──> ssh broker
                                                               ├─ ConPTY / paramiko channel
                                                               ├─ 会话注册表
                                                               ├─ reader / reaper
                                                               └─ replay buffer
```

- **front**：只做认证、broker 发现、HTTP/WS 代理和健康检查，不持有会话。
- **broker**：持有 `TermSession`、ConPTY/SSH backend、reader/reaper、输出队列和 replay buffer。
- local 与 ssh 的 front/broker 各自独立；重启其中一个不影响另一个。
- broker 只监听回环随机端口，端口文件位于 `%APPDATA%\<stateDir>\sessiond-brokers\<kind>.port`。
- web ↔ front 使用 `sessiond_token_local|ssh`；front ↔ broker 使用独立 `sessiond_broker_token_local|ssh`（权限 600）。

## 二、配置

```json
{
  "sessiondUrl": "http://127.0.0.1:6791",
  "sshSessiondUrl": "http://127.0.0.1:6792"
}
```

- front 端口仍由配置 URL 决定，缺省 6791/6792。
- broker 端口随机分配并通过端口文件发现，不需要手工配置。
- 守护进程不在线时对应会话列表返回 503，WS 收到 error 帧；另一个服务不受影响。

## 三、启动

```bash
python session_broker.py local   # 本机 ConPTY broker
python session_broker.py ssh     # SSH broker
python sessiond.py local         # locald front
python sessiond.py ssh           # sshd front
```

启动脚本：

- `start-session-broker-local.vbs` / `start-session-broker-ssh.vbs`：隐藏启动 broker，日志轮转。
- `start-locald.vbs` / `start-sshd.vbs`：隐藏启动 front。
- `start-hidden.vbs`：按 broker → front → watchdog → web 的顺序统一拉起。
- `watchdog.py` 每 30 秒分别检查 broker 与 front，连续 2 次失败只重启对应进程。

broker 自身有重复实例保护：已有健康实例时新进程直接退出。

## 四、web 侧代理

| 浏览器路径 | front | 说明 |
|---|---|---|
| `/api/terminal/ws` | locald front → local broker | WS 双向透传，帧协议不变 |
| `/terminal/api/ws` | 同上 | 旧路径别名 |
| `/api/terminal/sessions`、`DELETE /<id>` | locald front → broker | 列表与关闭 |
| `/api/ssh/ws` | sshd front → ssh broker | WS 双向透传 |
| `/api/ssh/sessions`、`DELETE /<id>` | sshd front → broker | 列表与关闭 |
| `/api/ssh/disconnect` | sshd front → broker | 结束该主机的全部 SSH 会话 |

浏览器仍只连 6789；frp 与登录鉴权保持原样。

## 五、能活过什么

| 场景 | 结果 |
|---|---|
| 重启/发布 web | 会话存活；页面 WS 断后自动重连并回放 |
| 只重启 locald front | 本机终端存活，SSH 不受影响 |
| 只重启 sshd front | SSH 存活，本机终端不受影响 |
| 重启 local broker | 本机终端断，SSH 不受影响 |
| 重启 ssh broker | SSH 断，本机终端不受影响 |
| broker 崩溃 | 对应服务的会话丢失；watchdog 拉起空 broker |
| 关机 / 注销登录 | 全部断（ConPTY 绑定登录会话） |

## 六、协议与兼容

- `hello` 帧带 `proto: 1` 与 `caps: ['replay','preempt','resize']`；front 原样透传。
- web 对外路径、帧协议、会话 id、抢占/resize/关闭语义不变。
- front 重启后 broker 感知旧 WS 断开并清除附着；浏览器重连新 front，再到同一 broker 附着并回放。
- broker 重启会丢会话，这是当前明确边界；tmux/screen、每会话 worker 是后续可选增强。

## 七、升级与回滚

- **front 升级**：只重启 front，broker 不动，会话存活。
- **broker 升级**：仍需重启 broker，对应会话会断，需要维护窗口。
- **首次切换**：旧 front 持有的活会话无法迁移到新 broker，需安排维护窗口：停旧 front → 起 broker → 起新 front。
- 回滚到旧 sessiond 同样需要停止 front/broker；旧会话不能自动迁回。

## 八、安全与排障

- broker 只绑定 `127.0.0.1`，随机端口降低暴露面。
- 令牌不进命令行、URL、日志、错误响应。
- `/health` 返回 `kind/pid/proto/caps/sessions/uptime`；front 额外返回 `brokerOk`。
- 日志：`locald.log` / `sshd.log`（front），`session-broker-local.log` / `session-broker-ssh.log`（broker）。
- 端口文件原子写；stale 文件由健康检查判定。
