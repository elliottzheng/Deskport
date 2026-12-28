# 部署与运维

本文覆盖：环境搭建（uv + Python 3.13）、`config.json`、启动方式、端口与防火墙、开机自启、依赖清单。
系统架构见 [architecture.md](architecture.md)，接口见 [api.md](api.md)。

## 环境要求

- **Windows 10/11**：终端依赖 pywinpty/ConPTY，抓屏依赖 `PIL.ImageGrab`，超时杀树依赖 `taskkill`，键鼠注入依赖 pynput。
- **uv**：包与 Python 版本管理（https://docs.astral.sh/uv/）。
- **Python 3.13**：`pyproject.toml` 声明 `requires-python >= 3.13`，`.python-version` 锁定 `3.13`；`uv sync` 首次运行会自动下载解释器。

## 安装与启动

```bash
uv sync
copy config.example.json config.json    # 填写密码
.venv\Scripts\python.exe app.py         # http://127.0.0.1:6789
```

启动行为：绑定 `0.0.0.0:<port>`，`debug=False`（无 reloader）、`threaded=True`（MJPEG 长响应与 WebSocket 依赖该模式）。使用 Flask 内置 werkzeug 服务器。

## config.json

最小配置：

```json
{"port": 6789, "password": "在这里填写你的访问密码"}
```

| 字段 | 默认 | 说明 |
|---|---|---|
| `port` | `6789` | 服务端口；仅启动时读取，改后重启 |
| `password` | `""` | 访问密码，明文存储；登录时实时读取，改后新登录立即生效 |
| `stateDirName` | `"web-platform"` | `%APPDATA%` 下运行时状态目录名；多实例时用不同名字隔离 |
| `terminalIdleTimeoutHours` | `0` | 无人附着的终端/SSH 会话回收宽限期；0 = 永不回收 |
| `workDirs` | 用户主目录 + `Documents` | AI 落点候选目录 |
| `fallbackDir` | `<第一个 workDir>\默认工作空间` | 低置信度兜底目录 |
| `inboxEnabled` | `false` | 收件箱扫描开关；关闭时 `inboxDirs` 不生效，可在设置页开启 |
| `inboxDirs` | 软件默认目录 | 收件箱观察目录；开启且为空 = 用户主目录下的下载/桌面/Documents 微信/QQ 目录 |
| `brandName` | `"Deskport"` | 顶栏、登录页与 PWA 名称；也可在设置页修改 |
| `aiCommand` | 自动 | 终端里启动的 AI CLI；空 = 探测 `omp` / `kimi`，都无则 `pwsh.exe` |
| `decisionApiKey` | 空 | SiliconFlow Key；空则使用本地词面匹配 |
| `pinnedApps` | `[]` | 控制台固定应用：开始菜单名或 `.exe/.lnk` 路径 |
| `trustedProxies` | `[]` | 受信任反代来源 IP/CIDR 列表；缺省不信任 `X-Forwarded-For`。部署在反代/隧道后（如 cloudflared 本机转发填 `["127.0.0.1", "::1"]`）时，网页登录/CLI 登录/联邦敲门限速按 XFF 真实客户端 IP 计（从链尾跳过受信任跳，防链头伪造） |
| `sessiondUrl` / `sshSessiondUrl` | `http://127.0.0.1:6791` / `6792` | sessiond front 地址。front 只做代理，实际 ConPTY/SSH 会话在独立 broker 中；**没有退回 web 进程内的兜底**。front/broker 不在时终端接口 503，由 watchdog 拉起 |

改密细节：

- **密码为空 = 无人能登录**：`auth.py` 的比对是 `if expect and compare_digest(...)`，空密码时条件恒假。
- **改密后旧会话不立即失效**：`secret_key` 由密码派生，但只在进程启动时计算一次；需要踢掉旧会话时重启进程。
- 配置文件缺失或损坏时回退默认值，服务可启动但处于空密码状态；排查登录问题先确认 `config.json` 可读。

## 端口与防火墙

- 默认 **6789**，绑定 `0.0.0.0`，局域网设备可经 `http://<本机IP>:6789` 访问。
- 页面、API、MJPEG、终端 WebSocket 共用同一端口，无需单独放行 WS。
- Windows 防火墙首次启动可能弹授权；也可手工放行 TCP 6789。
- 服务具备终端/命令/文件/键鼠能力，**不要直接暴露公网**；建议内网或 HTTPS 反向代理/VPN 之后使用。

## 开机自启（启动文件夹）

创建快捷方式：

```
%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\web-platform.lnk
  → wscript.exe "<仓库路径>\start-hidden.vbs"
```

`start-hidden.vbs` 会：

- 以隐藏窗口（`WshShell.Run` 样式 0）启动 `app.py`，`cmd >> run.log` 追加日志；
- 依次拉起 `start-session-broker-local.vbs`、`start-session-broker-ssh.vbs`、`start-locald.vbs`、`start-sshd.vbs`、`start-watchdog.vbs`；
- 探测 `http://127.0.0.1:<port>/login`，已有实例时直接退出，避免双开。

**不要改用 `WshShell.Exec`**：Exec 会给子进程分配可见控制台窗口。

取消自启：删除 Startup 目录中的快捷方式即可。重建：

```powershell
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut("$([Environment]::GetFolderPath('Startup'))\web-platform.lnk")
$lnk.TargetPath = "$env:SystemRoot\System32\wscript.exe"
$lnk.Arguments  = '"<仓库路径>\start-hidden.vbs"'
$lnk.WorkingDirectory = '<仓库路径>'
$lnk.Save()
```

## 多实例（开发/测试）

复制一份目录，复制 `config.example.json` 为 `config.json`，改 `port` 与 `stateDirName`：

```json
{"port": 6788, "password": "dev-password", "stateDirName": "web-platform-dev",
 "sessiondUrl": "http://127.0.0.1:6891", "sshSessiondUrl": "http://127.0.0.1:6892"}
```

两个实例的状态目录、端口、会话守护进程互不影响。`deploy.ps1` 假定源目录与目标目录是同级兄弟目录，按需使用或忽略。

## 会话 front / broker

`sessiond.py local|ssh` 是薄 front，`session_broker.py local|ssh` 持有 ConPTY/SSH 会话。broker 绑定回环随机端口，端口文件在 `%APPDATA%\<stateDir>\sessiond-brokers\`，front 自动发现。

- 重启 web 或 front：会话存活，浏览器重连后回放。
- 重启 broker：对应会话丢失，需要维护窗口。
- 首次从旧 sessiond 切换需停旧 front、起 broker、再起新 front；旧活会话不能迁移。
- front 升级只重启 front；broker 升级需单独安排窗口。
- 详细架构与失败矩阵见 [sessiond.md](sessiond.md)。

## agent node（front/worker）

agent node 在任意主机上托管 `kimi acp` 会话、对 hub 暴露 HTTP API（默认端口 8622），
front/worker 拆分（批次 NODE-SPLIT）：**front 无会话态**（HTTP 面 + 注册表 + worker 管理），
**worker 一会话一进程**（detached，持有 kimi 子进程）。协议、API 与目录要求见
[agent_node/README.md](../agent_node/README.md)，设计与停车回收协议见
[plan/node-process-split.md](plan/node-process-split.md)。本地 node、SSH 隧道后的远程
node、联邦成员的 node 跑同一份代码，无节点类型分支。

| 场景 | 做法 |
|---|---|
| 本机（Windows） | 看门狗 `anode` 检查项盯 `http://127.0.0.1:8622/health`，连续 2 次失败由 `start-agentnode.vbs` 拉起 front；worker 由 front 按需派生，无需手动管 |
| 远程/Linux | 拷贝 `agent_node/` 目录到目标机（平铺亦可，零第三方依赖、拷目录即跑）→ 建令牌文件（绝不进进程参数）→ `setsid nohup` 起 front；开机自启走 crontab `@reboot` |

数据目录（`--data`，缺省 `~/.deskport-agent-node`）：`sessions.json` 会话存档 +
`workers/<sid>.port|spec.json` 活 worker 定位（front 重启后据此贴回）。令牌文件权限
600；历史事故：Python 3.10 解释器 + 明文 `--token` 的组合让自启从未真正成功过，
解释器必须 ≥3.11。

**升级（无损语义，两种粒度）**：

| 场景 | 做法 | 代价 |
|---|---|---|
| 只升 front 代码（常规路径） | 拷新代码 → 按 PID 重启 front（勿用模糊匹配 pkill，避免误杀） | 秒级 API 抖动；**在途会话零死亡**，旧 worker 跑完自然退 |
| 在途会话立刻用上新 worker 代码 | 停车回收：切 `default` 模式等审批挂起（或直接 cancel 当前轮）→ 确认静止 → 停该 worker（`DELETE /api/sessions/<sid>`）→ hub 侧发任意消息 resume | 分钟级；被中断的只是一个阻塞中的轮次，对话上下文不丢 |

升级完成度观测：`GET /health` 的 `workers.codeStamps` 旧戳归零 = drain 完成；
kimi CLI 二进制升级同走停车回收（旧 kimi 子进程随旧 worker 退出）。
node 不在 `deploy.ps1` 的重启清单里，远程 node 升级从"维护窗口"降级为常规操作。

hub 侧接入字段：`localAgentNodePort`（>0 启用本机 node 托管 engine=acp 任务，
web 重启任务无感存活）与 `agentNodes[]`（远端 node：`name`/`url`/`token`/`via`/`remote`，
`via` 填 SSH 主机时经隧道转发，token 照常生效）。

## 依赖清单

直接依赖（`pyproject.toml`，版本以 `uv.lock` 为准）：

| 包 | 用途 |
|---|---|
| flask / flask-sock / simple-websocket | Web 与 WebSocket |
| psutil | 系统信息与进程管理 |
| pillow | 抓屏与 JPEG/缩略图 |
| pynput | 键鼠注入 |
| pywinpty | ConPTY 终端 |
| requests | 远程下载与内部健康检查 |
| paramiko | SSH/SFTP |

测试依赖（dev 组）：pytest、websocket-client、pyflakes。

## 版本标识（build / commit）

- `build`：部署时间戳或开发环境缓存戳，只用于静态资源 `?v=__BUILD__` 缓存失效和发布序号；同一份代码重复部署可以有不同的 `build`。
- `commit`：git 完整 HEAD hash；`codeRev` 在 dirty 工作树时追加 `-dirty`，是跨实例判断“是否同一份代码”的权威标识。同一干净 commit 的部署、git 拉取和联邦推送成员返回相同 `codeRev`。
- `dirty`：当前代码是否有未提交改动；旧部署缺该字段时按 `false` 处理。

非 git 部署把元数据写入安装根目录的 `.deploy-version`，格式为 JSON：

```json
{"build":"20261219-101500","commit":"0123456789abcdef0123456789abcdef01234567","dirty":false}
```

`deploy.ps1` 从源仓库 `git rev-parse HEAD` / `git status --porcelain` 取值；联邦更新由 bundle 的 `_manifest.json` 带入，`tools/fed_apply.py` 落盘时写入成员目录。`.deploy-version` 仍不进入联邦包。

兼容与迁移：

- 非 git 部署中的旧纯时间戳文件继续作为 `build` 使用，`commit` / `codeRev` 为空，页面显示“未知”，不会把时间戳伪装成 git 版本。
- git 仓库（含 worktree 的 `.git` 文件）完全忽略 `.deploy-version`，始终以当前 HEAD 和 git 状态为准；`build` 取短 HEAD，dirty 时追加进程启动时间戳。因此开发目录残留的旧 `.deploy-version` 不会再误导版本判断，也无需手动删除。
- 重新执行部署或联邦推送后，非 git 实例会补齐 JSON 元数据。部署冒烟会核对部署后的 `commit`。

## 升级

改 `pyproject.toml` 后执行 `uv sync`，`uv.lock` 随之更新并入库。运行 `python -m pytest tests -q` 与 `python tools/check_structure.py` 后再发布。agent node 的升级不走本流程（不在 deploy.ps1 重启清单内），见上文「agent node（front/worker）」一节。

## 发布（deploy.ps1）

在 dev 目录执行 `powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1`：precheck（py_compile / 结构 / 前端门禁）→ **排空** → 备份 → robocopy 同步 → 按需重启守护进程与 web → smoke，失败自动回滚。

更新摘要构建绑定：precheck 运行 `tools/check_update_summary.py`，摘要缺失或格式错误立即失败；`build` 缺省兼容旧格式，但门禁明确打印「未绑定 build」。同步后、重启前，`deploy.ps1` 把本次发布戳（与安装目录 `.deploy-version` 同一值）原子写入 `update-summary.json.build`，因此仓库模板可留空 build，成员也不会拿到旧构建的说明书。写入失败会中止部署；冒烟失败回滚时，备份中的旧摘要与旧 `.deploy-version` 一起恢复。需要单独校验目标构建时可运行 `python tools/check_update_summary.py update-summary.json <expected-build>`，缺省或不一致均返回非零。

排空（批次 DR，缺省开启）：同步代码前调用本机 `POST /api/system/drain`，中枢停止接受新的一轮开始（新消息/新任务照常排队），等在飞回合自然结束（缺省 300s，`-DrainTimeoutSec N` 调整）；超时不阻塞部署——仍在跑的任务标记 `pausedBy=restart`，web 重启后由批次 L3 自动续接。`-NoDrain` 跳过排空恢复旧行为（会打断正在进行的一轮）。web 不在跑时排空调用失败不阻塞部署。

公告两步（批次 BD 起强制，漏发 = 上线流程不合规）：部署流程一启动就向所有 active 主管发上线预告（`warn`），冒烟通过后发完成通告（`info`）。预告无条件触发——排空只是有在飞回合时的优雅等待，没任务就直接部署，两种路径都要预告；`-DryRun` 只做预检不部署故不发。令牌取 `-AnnounceToken` 参数或 prod config 的 `announceToken`（公告专用令牌，只放行 announce 端点，须独立随机生成、禁止复用全权/联邦令牌；`federationToken` 仅旧回退且常为空）；都没有只警告不阻塞。首句两个数字可调（`-AnnounceLeadMin` 缺省 1、`-AnnounceDurationMin` 缺省 6），完成通告摘要取 `-AnnounceSummary`。

> 注：公告端点随本批上线。**首次部署**时旧代码还没有该路由，预告会发失败（不阻塞部署）——部署前用 `POST /api/settings/leads/<lid>/inbox` 给各 active 主管手动补一条即可，之后的部署全自动。
