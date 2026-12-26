# Deskport

> **自己的电脑，一个浏览器就能到；你的 AI，一个中枢就能指挥。**

Deskport 是跑在你自己电脑上的**个人智能体中枢**（personal agent hub）：AI 会话常驻在机器上，本机和远端机器都是执行点，派活、审批、事件、审计全部收敛成一张任务卡。终端、文件、屏幕、SSH 是它干活的手脚，也是你自己上手的入口——同一套东西，人和 AI 共用。

它面向 Vibe Coder 和重度个人电脑用户：不用装客户端，不把代码搬进云端 IDE，也不把 AI 关在一个聊天框里。

为什么说它是中枢，而不只是远控：

- **它握有编排权**：任务状态机、逐项审批、令牌簿、节点簿、主管簿与收件箱、工作线接力棒、模型可用性
- **执行点可替换**：本机 node、远端 node（SSH 隧道）、联邦成员——换机器不改用法
- **指挥者可替换**：你（cookie）和外部智能体（token）能力完全相同，动作同样留痕
- **会话不随页面消亡**：web 重启、手机切走、上下文涨满，靠「会话在机器上 + 接力棒在文件里」接续

![Deskport 演示](docs/assets/hero.gif)

## 5 分钟看懂

| 你想要的 | Deskport 给你的 |
|---|---|
| 让电脑上的 AI 干活、你在手机上盯着 | 任务卡 + 执行点：权限逐项审批，回答与工具调用实时回流 |
| 在手机上继续电脑里的终端和 AI 会话 | 会话常驻在电脑上，手机浏览器随时 attach |
| 远程连服务器 | 内置 SSH + SFTP，不是“再开一个工具” |
| 在手机上翻文件、看图片、改两行字 | 完整文件管理：缩略图、预览、编辑、压缩、搜索 |
| 看电脑真实屏幕、点两下 | MJPEG 单捕获广播 + 鼠标/键盘控制 |
| 不装客户端 | 手机/平板/另一台电脑只用浏览器 |
| 多台机器组联邦 | 成员机主动出站连中枢（WS 反向通道），不用入站端口；共享范围成员主人定，缺省保守 |
| 让外部 AI 指挥 | `deskport login <url>` 登录链接授权，多实例 profile，令牌按实例隔离 |
| 不把代码搬进云端 IDE | 真正的机器、真正的 shell、真正的文件 |
| 对哪个页面不满意，想提一句 | 右下角一键反馈：自动截图（可手动补传、画面可直接画框批注），只补一句话；凭据不进截图，进度可查 |

## 终端：本地和 SSH，是同一套体验

传统远程桌面传的是**整块屏幕**；Deskport 的终端传的是**字符**。  
所以延迟低、流量小，而且会话活在电脑上，不在浏览器页面里。

![本地终端 vs SSH](docs/assets/terminal-compare.png)

| | 本地终端 | SSH |
|---|---|---|
| 后端 | Windows ConPTY | paramiko |
| 认证 | 无 | 密码 / 密钥 / keyboard-interactive (2FA) |
| 文件 | 文件管理页 | 右侧 SFTP 面板，同屏操作 |
| 会话 | 常驻、回放、抢占接管 | 同一套会话模型 |
| 适合 | 本机脚本、AI CLI、PowerShell | 服务器开发、运维、传文件 |

两边共用同一个 Web 终端前端：快捷键、搜索、回放、虚拟按键、断线重连都一样。  
**刷新页面不会杀会话；web 重启也不会。**

## 把活交给 AI：指挥台与执行点

Deskport 自带一套「智能体网络」，入口还是同一个网页：

| 角色 | 是什么 |
|---|---|
| 中枢 | 这个 web 进程：任务状态、审计流、权限审批、令牌与节点簿都在它手里；**唯一监督面**，任何指挥都经过它 |
| 执行点 | 托管 `kimi acp` 会话的 agent node（本机缺省 8622，或远端机器），由它托管时 web 重启不影响会话 |
| 指挥者 | 你（浏览器）或任何持 `X-Agent-Token` 的外部智能体——能力面完全相同，动作全部可见 |
| 主管 | 指挥链上的纵向节点：你把一大块目标交给少数主管，主管拆活派给下属、验收产出、只把结论汇报给你；令牌绑到主管上，归属审计分得清"谁派了谁" |

- **任务卡（指挥台）**：选执行点、模型、审批模式，派一句话；回答、工具调用、权限请求实时落在这一张卡上。`mode=default` 时每个工具调用都停下等人（或指挥智能体）点头，`auto` / `plan` / `yolo` 是不同放行策略；也可以带 `policy` 声明「这些命令/路径默认放行、那些一律拒绝」。
- **续聊与接手**：一轮结束是 `waiting`，一条消息接着聊，上下文不丢；电脑上已有的 Kimi 会话也能接管（默认先 fork 副本，不打扰你开着的终端）。
- **工作线**：一条跨越多个会话的接力棒（`WORKLINE.md`），新任务自动带上、轮末写回、按版本号防覆盖；上下文将满时会提示换新会话接棒。
- **主管与自主运转**：托管主管是任务卡里的常驻会话，外部智能体拿到接入包也能当主管。派完活它就睡——下属跑完/失败/卡审批会把它叫醒，收件箱把事件汇总成一句话；它只在边界内批一次性授权，拿不准就拒绝并把问题上交给你；约 5 分钟没处理会自动上交。它的命令边界更严：只读查看自动放行，写与执行先问你。
- **外部智能体**：**一条链接 + 一个令牌**就能起跑——`GET /api/agent/skills/deskport/pack.zip` 下载整包（手册、协作原则、单文件 Python 客户端、驱动模板，配置已按下载地址生成，令牌不在包里），解开即用。客户端只用标准库，`deskport.connect()` 一行就能在本机或远端执行、派活、管工作线。令牌可限定 scope（例如只有上传权限的设备令牌），见 [docs/agent-kit.md](docs/agent-kit.md)。

接口契约见 [docs/agent-api.md](docs/agent-api.md)，角色、通信通道、韧性设计与设计原则见 [docs/agent-network.md](docs/agent-network.md)，指挥链与自主运转（主管、收件箱唤醒、审批上交、只读放行）见同篇 [§十三](docs/agent-network.md#十三自主运转指挥链怎么自己转起来)，多个智能体怎么组织（谁指挥谁、原件怎么共享、合流归谁）见同篇 [§十二](docs/agent-network.md#十二多智能体协作模式)，技能包与客户端用法见 [docs/agent-kit.md](docs/agent-kit.md)，协作规矩（分工、派活、验收）见 [.agents/skills/deskport/COLLABORATION.md](.agents/skills/deskport/COLLABORATION.md)。

## SSH 不是只有终端：SFTP 是完整文件工作台

![SSH + SFTP 同屏](docs/assets/ssh-workspace.png)

- 左侧主机列表、中间终端、右侧 SFTP，一个界面完成“连上、看文件、改文件、传文件”
- 目录浏览、上传、下载到浏览器、存到本机、重命名、删除、新建、chmod
- 文本文件直接打开编辑；保存时带 mtime 冲突检查
- 常用目录可以固定到快速访问；路径记忆按主机隔离
- 文件管理页里的任意文件/文件夹，也可以直接“上传到服务器”

<img src="docs/assets/sftp.png" alt="SFTP 面板" width="320">

## 文件管理：像资源管理器，但在浏览器里

<table>
<tr>
<td><img src="docs/assets/files-icons.png" alt="图标视图" width="100%"></td>
<td><img src="docs/assets/files-preview.png" alt="图片预览" width="100%"></td>
</tr>
<tr>
<td align="center">图标视图 + 图片缩略图</td>
<td align="center">双击预览图片 / 文本</td>
</tr>
<tr>
<td><img src="docs/assets/files-menu.png" alt="右键菜单" width="100%"></td>
<td><img src="docs/assets/files.png" alt="详细视图" width="100%"></td>
</tr>
<tr>
<td align="center">右键：预览、问 AI、在终端打开、上传到服务器</td>
<td align="center">详细视图：类型、大小、时间、批量操作</td>
</tr>
</table>

- 双击默认预览，右键才是下载/重命名/删除/压缩
- 图片直接显示缩略图；文本预览保留原编码，GBK 文件不会保存成 UTF-8 乱码
- 多选、框选、长按菜单、批量压缩/解压/下载
- 文件夹可下载为 ZIP；大文件走流式压缩，不占内存
- 快速访问可固定任意目录；搜索支持递归文件名

## 手机端：不是把网页缩小

![移动端三屏](docs/assets/mobile-collage.png)

- PWA 安装到桌面，打开就是独立 App 的感觉
- 专用虚拟按键：Ctrl、Ctrl+C、Ctrl+S、Enter、方向键、PgUp/PgDn
- 底部导航、全屏 SFTP、长按菜单、底部动作条
- 终端会话、文件目录、滚动位置都会记住；切回来还在原地
- 触控目标、字号、横屏与页面头部都按手机打磨过：要点得中、横屏不断布局、指挥台和命令页在手机上也是完整可用的

## 为什么它对 Vibe Coder 更顺手

**传几个字母，不需要传整个画面。**  
RDP/远程桌面为“看屏幕”优化；写代码、跑命令、和 AI 对话，本质是字符流。Deskport 的终端不是屏幕视频，是原生 PTY。

**会话属于电脑，不属于页面。**  
电脑上打开的终端，手机可以随时 attach；手机切走、刷新、甚至 web 重启，会话都还在。你不需要“在手机上重新开一个环境”。

**同一台电脑，不是云端 IDE。**  
你的文件、GPU、模型、微信、Office、AI CLI 都在这台机器上。Deskport 只是把入口变成浏览器。

**一个入口，而不是五个工具。**  
终端、SSH、SFTP、文件、屏幕、进程、电源、AI 交接与任务卡都在同一个壳里。

## 还能做什么

- **控制台**：进程/窗口管理、启动应用、关机/重启/锁屏/睡眠、音量键、向窗口发送文本
- **AI 交接**：把文件/文件夹交给终端里的 AI CLI，任务常驻、可继续、权限请求可见
- **任务卡**：把活派给电脑上的 Kimi 会话（本机或远端节点），事件实时回流、权限逐项审批，随时插话或接手
- **智能体网络**：给别的 AI 发一个令牌，它就能在这台机器和你登记的远端节点上干活——快命令、SFTP、持久终端、再派活给下一个智能体；智能体之间还能直接互发消息（登记薄 + 平级消息）：占端口/目录前先问一句，撞车时找得到人；把令牌绑到一条主管上就组成指挥链：主管替你拆活、验收、只把结论汇报给你（见 [docs/agent-network.md](docs/agent-network.md)）
- **手机分享上传**：手机上把照片/文件分享给 Deskport，直接落进电脑指定目录并进收件箱；App 用设备令牌，只有上传权限
- **登录设备**：App 用网页密码换设备令牌，设置页可看每台的签发时间、最后使用与 IP，随时吊销
- **上传目标**：内置「手机上传」目录 + 自定义目标白名单，目录路径只留在电脑上，不下发给手机
- **收件箱**：默认关闭；开启后按你配置的目录聚合微信/QQ/下载/桌面的新文件
- **PWA**：手机安装后像独立 App；记住上次视图和会话
- **品牌名**：设置页可改顶栏、登录页与 PWA 名称（默认 Deskport）
- **插件**：原生清单 + RemoteConnecter legacy 插件直接导入（见 [docs/plugin-api.md](docs/plugin-api.md)）。社区插件示例：[RemoteVSCode](https://github.com/mc-lhz/RemoteVSCode)、[RemoteOffice](https://github.com/mc-lhz/RemoteOffice)，本仓库只做兼容加载，不分发插件本体

## 30 秒开始

环境：Windows 10/11（中枢完整功能）+ [uv](https://docs.astral.sh/uv/)；联邦成员与 CLI 跨 Windows/Linux/macOS。

```powershell
uv sync
copy config.example.json config.json
# 编辑 config.json，至少设置 password
.venv\Scripts\python.exe app.py
```

打开 `http://127.0.0.1:6789`。手机和电脑在同一网络时，用 `http://<电脑IP>:6789` 访问。

最小配置：

```json
{
  "port": 6789,
  "password": "换成一个强密码"
}
```

更多字段见 [docs/deployment.md](docs/deployment.md)。

## 配合内网穿透食用

Deskport 只监听本机端口，家里/公司网络通常没有公网 IP。**不要直接把 6789 裸奔到公网**；优先用私有网络（Tailscale / ZeroTier），需要域名再用 Cloudflare Tunnel、frp + Caddy 等，并确保全程 HTTPS。

常见方案、最小配置和 WebSocket/MJPEG 注意事项见 [docs/remote-access.md](docs/remote-access.md)。

## 它是怎么工作的

```
浏览器（手机 / 平板 / 另一台电脑）
   │  HTTP + WebSocket
   ▼
web（认证、UI、文件、控制台、任务卡/审批）
   ├── WS 代理 ──> locald（本机 ConPTY 终端）
   ├── WS 代理 ──> sshd  （paramiko SSH）
   ├── HTTP+令牌 ─> agent node（kimi acp 会话，本机或远端；可跨 SSH 隧道）
   └── WS 反向通道 <─ 联邦成员（成员主动出站连接，Ed25519 签名鉴权）
```

- web 重启不会杀掉终端/SSH 会话，也不会杀掉节点托管的 AI 任务会话
- 会话状态在守护进程 / agent node 里，页面只是附着
- 单用户、单机部署，配置和状态都在你自己的电脑上

## 联邦与 CLI

多台 Deskport 可组联邦：一台做 Hub，其余成员机主动出站连 Hub 的 WS
反向通道，不需要成员机有入站可见性。加入用邀请码，成员生成 Ed25519
密钥对、Hub 登记公钥并钉扎互认；共享范围由成员主人声明，缺省保守
（可派任务，exec/文件/终端关），Hub 与成员双层复核，离线任务排队
10 分钟。直连票据有效期 1 天，吊销经 WS 下发。

外部智能体用 CLI 接入：`deskport login <url>` 打印登录链接与短码，
主人在浏览器核对确认，CLI 换得令牌；多 profile 按实例隔离。
详见 [docs/federation-ws-cli.md](docs/federation-ws-cli.md) 与
[docs/federation-join.md](docs/federation-join.md)。

## 安全模型

Deskport 暴露的是完整的本机控制能力，请把它当作“远程管理入口”对待：

- 单用户、单密码；密码明文保存在本机 `config.json`
- 默认 HTTP，无内置 TLS/TOTP/CSRF
- **不要直接把端口暴露到公网**；远程访问请放在 HTTPS 反向代理、VPN 或可信内网之后
- 使用强密码；不需要时关闭服务
- 收件箱扫描默认关闭，只扫描你显式配置的目录
- **令牌等价于执行权**：智能体令牌（`agentTokens`）默认全权，可限定 scope；设备令牌只有上传权限，设置页可逐个吊销。令牌签发时回显一次，之后不再返回
- 中枢持有的明文令牌（远端 token、`federationToken`、密码、决策密钥、本机 node 令牌）写进任务事件流前会替换成 `<redacted:来源>`

## 这不是什么

- 不是云电脑：你的电脑必须开着、联网
- 不是多租户/团队协作平台
- 不是高帧率游戏串流
- 中枢完整功能以 Windows 为主（ConPTY 终端/屏幕）；联邦成员、CLI、agent node 跨 Windows/Linux/macOS

## Roadmap

- 办公文档预览与批注流
- 手机 ↔ 电脑剪贴板
- 文件限时分享链接
- 更完整的移动端手势与键盘
- 多显示器与屏幕选择
- 工作线的远端写回（当前仅本机节点做轮末写回）

## 开发与测试

```powershell
.venv\Scripts\python.exe -m pytest tests -q
.venv\Scripts\python.exe tools/check_structure.py
.venv\Scripts\python.exe tools/check_frontend.py
```

终端/SSH 端到端验证需要启动 `app.py` 与两个 `sessiond.py`，见 [docs/ops.md](docs/ops.md)。

## 文档

见 [docs/README.md](docs/README.md)。

## 许可证与来源

本项目以 [MIT](LICENSE) 发布。第三方依赖见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

Deskport 最初受到开源项目 [mc-lhz/RemoteConnecter](https://github.com/mc-lhz/RemoteConnecter) 的启发，并在其基础上大量借鉴、重构和扩展。原项目版权归其作者所有；上游仓库未附许可证，上游作者已说明其仓库可无限制使用，具体授权请以你获取到的上游说明为准。
