# 设置 — 密码、收件箱、品牌、登录设备、智能体令牌、我的权限、上传目标与任务探测

单用户系统，设置页负责修改访问密码、收件箱扫描开关、品牌名称，以及管理登录设备和手机上传目标，不做多账号/权限。

## 页面

- 入口：顶栏右侧「设置」（所有页面可达）。
- `/settings`：
  - 修改密码：当前密码、新密码（≥6 位）、确认新密码；成功后提示并跳转 `/login`，所有已登录设备立即失效。
  - 收件箱扫描：默认关闭；开启后可添加/移除观察目录。目录留空时使用软件默认目录（下载/桌面/Documents 下的微信/QQ）。
  - 品牌名称：显示在顶栏、登录页与 PWA 名称；默认 `Deskport`，保存后刷新页面生效。
  - 任务执行目录与模型探测：任务页选择远端执行点后，cwd 留空会显示并提交该节点的 `defaultCwd`；模型探测超时可在 `config.json` 的 `modelProbeTimeoutSec` 调整，也可通过 nodes/probe API 查看或对单次探测覆盖。
  - 登录设备：列出 App 用网页密码换到的设备令牌（名称 / 签发时间 / 最后使用 / 最后 IP），可逐个吊销。令牌只在签发时回显一次，列表不含哈希；吊销后该设备需重新登录。
  - 智能体令牌：签发 / 查看 / 吊销外部智能体用的长效令牌（名称 / 权限档位 / 签发时间）。三档权限：全权（可执行命令、读写文件、建任务，选它时页面有醒目警告）、上传与派活、仅派活。明文只在新建成功时于页面内显示一次（带复制按钮与「关闭后不再显示」提示），服务端只存 SHA-256；吊销即时生效，且不允许删掉最后一条全权令牌。
  - 我的权限：只读卡片，显示当前主体（人 / 智能体 / 设备 / 联邦成员）、生效的规则表（`动作 @ 资源` + 来源）与 6 条固定示例判定（✓/✗，禁用的灰字写 `deny`）。三态与「联邦可写目录」同款：加载中 / 加载失败都只说「没加载出来」，**绝不在没拿到数据时下"你什么都没有权限"的结论**。详见下面「我的权限（只读）」一节。
  - 上传目标：内置「手机上传」（= `phoneUploadDir`，只读、不可删）+ 自定义目标增删改。自定义目标可改显示名与目录，`id` 由服务端生成、编辑时保持不变（App 已保存的目标不会失效）；保存即全量替换自定义列表。
  - 多机联邦：本机联邦令牌（留空 = 关闭联邦，别的机器再也进不来）+ 远端列表（id / 名称 / 地址 / 对方联邦令牌 / 接收策略：`terminal` 合并终端会话、`files` 只读浏览成员文件、`filesWrite` 允许写成员文件、`apps` 外接应用白名单）。每台远端卡片上有一个「只读 / 可写 / 未接文件」标识，`filesWrite` 的勾选框在 `files` 未勾选时禁用。
  - 联邦更新：本机作为成员的接收开关与自拉源；作为中枢时显示摘要过期警告、成员构建/摘要差异、更新开关与内部执行点健康摘要。可单台推送，也可「推送到全部可达成员」并查看逐台成功、失败、跳过原因；成员忙时沿用等待空闲语义。详见 [federation-update.md](federation-update.md)。
  - 执行点：本机执行点只读展示；远端执行点显示名称、地址、SSH 隧道/远端地址、模型数/默认模型、连通状态、令牌是否已配置与并发上限，可新增、编辑（令牌留空不改）、删除和测试连接。测试会展示节点 `/health` 上报的模型数、默认模型、OS、shell 与默认目录。
  - 联邦可写目录：成员端写根白名单（见下节），可增删；列表为空时页面明确写出「带 `X-Deskport-From` 的联邦转发写请求一律 403」，加载中/加载失败时只说「没加载出来」，绝不下"一律拒绝"的安全结论。
  - 给外部智能体：只读卡片，显示 `http://<当前地址>/api/agent/handbook` 与复制按钮。这条 URL 是**公开**的接入手册（无需令牌，令牌另行发放）；`config.handbookEnabled=false` 时该端点连同公开工具箱 `GET /api/agent/tools`（手册「工具箱」一节指向的客户端/驱动下载地址）一起 404，卡片仍显示地址但不保证可用。
  - 执行点：本机 node 只读；远端 node 可新增、编辑、删除与测试。另可从一个已保存的 SSH 主机一键部署 Linux node，填写可选节点名/端口、是否自动安装 kimi、是否同步 hub kimi 配置；提交后轮询步骤进度，成功刷新列表，失败显示失败步骤与原因。

## 执行点与 SSH 一键部署

`agentNodes[]` 是远端 node 的注册表。管理面只返回 `tokenSet`，令牌明文不回显；编辑时留空表示保留原值。名称 1–24 字、不可重名，`local` 是本机保留名；`via` 必须是 SSH 主机库中的 id 或名称，`remote` 为 `host:port`。

一键部署入口为 `POST /api/settings/agent-nodes/deploy`，作业在内存中保留最近 20 个，同一 SSH 主机同时只允许一个作业。流程为：Linux/Python≥3.11/kimi 预检 → 必要时安装并校验 kimi → 同步配置（已有配置先备份，剔除 `[[hooks]]`，权限 600）→ SFTP 上传 `agent_node/` 的 `.py`/README → 复用或生成远端令牌 → systemd 优先，无权限时 `setsid/nohup + @reboot crontab` → 远端 `/health` → 中枢直连 8 秒，失败后经 SSH 隧道重试 → 健康成功才写 `agentNodes[]`。

- 支持边界：首期只支持 Linux；systemd 需要 root 或 `sudo -n`，否则降级到用户 crontab。目标机需有 `curl` 与 Python≥3.11。
- 重名策略：同名且同机（同 URL 主机/端口或同 `via`）可更新；异机重名在改动远端前拒绝。
- 安全：令牌只走远端 token 文件与中枢配置，不进进程参数、步骤消息或日志；同步配置只在内存中剔除 hooks，响应不含配置内容。
- 失败残留：健康失败不写中枢配置；远端已上传的文件、已安装的 kimi 或已启动服务可能保留，重试会复用 token 并覆盖更新。

## 任务执行目录与模型探测超时

- 远端执行点（agent node / 联邦成员）建任务时，显式 `cwd` 优先；留空采用节点 `/health` 上报的 `defaultCwd`。没有缺省值才返回 400。缺省值仍受 cwd 长度、平台语法与 `cwdRoots` 校验，任务记录、创建事件和响应都记录实际采用的目录。
- 模型探测超时配置键为 `modelProbeTimeoutSec`，缺省 `30` 秒，合法范围 `5–600` 秒；非法值回退 30 秒。配置按 mtime 热读，无需重启。
- `GET /api/tasks/nodes` 顶层返回 `modelProbeTimeoutSec`；`POST /api/tasks/nodes/<node>/probe` 接受 `{models?, timeout?}`，`timeout` 覆盖本次探测并在响应 `timeoutSec` 回显。节点侧 `/api/probe-models` 的 `timeout` 参数保持兼容，范围同样限制为 5–600 秒。
- 工作项创建前的同步预检等待 `modelProbeTimeoutSec + 5` 秒（缺省 35 秒），避免预检先于节点探测结束。
- `/api/tasks/nodes?modelStatus=1` 的 `modelStatus` 条目保留 `reason`：`timeout` 为探测超时，`unavailable` 为非零退出、后端错误或模型不存在等明确失败，`ok` 为可用。超时错误文案含「探测超时(Ns)」，明确失败文案含「不可用」及原始原因。
- 明确失败缓存 24 小时；超时只缓存 60 秒，过期后视为未探测，可自动补测。手动 probe 强制绕过缓存；同模型仍在排队/运行时跳过重复入队（去重）。

## 联邦写（一）：成员端可写目录

本机作为**成员**被别的 Deskport 写文件时，落点必须落在 `config.federationRoots` 的某一项之下。设置页「联邦可写目录」卡片就是这个列表，保存即全量替换、立即生效（无需重启）。

- 每项先经 `modules/federation/write.normalizePath`：展开 `~`、剥 `\\?\` 长路径前缀；本地路径再 `realpath` 解析软链与 `..`，UNC 只做文本归一（不触网，见 `federation/write.py` 模块说明）。再与落盘路径按 `normcase`+`normpath` 比前缀。相对路径、`..`、盘符相对路径（`C:foo`）、设备路径（`\\.\...`）一律 400，错误信息指明是第几项。
- 上限 `MAX_ROOTS = 20`；重复项自动去重（按归一化后的真实路径）。
- **空列表 = 带 `X-Deskport-From` 的联邦转发写一律 403**（不是「不校验」）；本机自己的文件操作、不带该头的请求、只读浏览都不受该列表约束。页面对空列表有专门的橙色提示，避免用户以为配错了。
- 存在性只做一半校验：路径**存在且不是目录** → 400（文件不能当根）；路径不存在仍放行（目录可能还没建、UNC 共享可能临时离线）。UNC 不做存在性探测——离线共享一次 `stat` 也会等网络超时。
- 写入走 `config.setFederationRoots()` → 原子写回 `config.json` 并失效配置缓存，因此 `federation_write.roots()` 下一次调用就拿到新值。

## 联邦写（二）：中枢端的「允许写」

本机作为**中枢**把写请求转发到某台远端时，需要该远端条目的 `remotes[].filesWrite = true`（缺省 `false`）。远端卡片上的「允许写它的文件」勾选框对应此字段：

- `files` 未勾选时写勾选框禁用；保存时若 `files=false`，服务端收到的 `filesWrite` 也强制为 `false`（`files=true` 仍只是只读）。归一发生在两处：`POST /api/settings/federation/remotes` 落盘前，以及 `config.getRemotes()` 读的时候——所以手改 `config.json` 写出 `files=false, filesWrite=true` 也会被读成只读，页面不会出现"勾着但灰掉 + 徽标说未接文件"的矛盾态。
- 卡片右上角的徽标：`未接文件`（`files=false`）/ `只读`（`files=true, filesWrite=false`）/ `可写`（两者都为 `true`）。关掉「允许写」并保存，下一个写请求立刻 403。
- 写是否真正成功还取决于成员端白名单（上一节）：**两边都要配**，缺一边就是只读。

## 我的权限（只读）

`GET /api/capability/me` 把「当前这个会话 / 这个令牌能干什么」摊开给请求方看——设置页「智能体令牌」卡片下面的「我的权限」卡片就是它的网页版，持令牌的程序也可以直接打同一个端点。只读：没有保存按钮，也不能在这里改规则（撤销走设备/令牌页的吊销；规则收紧是后续阶段的事）。

- **主体**（`principal.kind`，映射用 `modules/capability.py` 的 `principalOf`，不另写一套）：网页 Cookie 会话 = `human`；`X-Agent-Token` 内置智能体令牌 = `agent`；设备令牌 = `device`；联邦令牌（`X-Deskport-Token`）= `remote`。`principal.name` 对人取操作系统登录名（取不到记「面板」），对令牌取令牌名（联邦记「联邦:<来源>」）。
- **规则表**（`rules`）用 `capability.rulesForToken` 的同源结果，每条带 `source` 说明来处：`capabilities`（令牌的新字段）/ `scope:<名>`（老 `scopes` 逐条映射）/ `default-full`（两者都没有 = 全权，向后兼容）。人的规则是硬编码的 `*@*`，来源 `human-default`——**不为此在 config 里存一份**，那是把「人默认全权」从语义降级成配置，属于后续阶段。
- **示例判定**（`decisions`）固定 6 条：本机建任务 `task:create@node:local`、本机读文件 `share@node:local`、本机执行命令 `exec@node:local`、远端写 `file:write@node:<第一台远端>`、远端读 `file:read@node:<第一台远端>`、配置写 `config:write@node:local`；没有远端时就只问本机那 4 条。判定走 `capability.decide` 对同一份规则表现算，不是另一套逻辑。
- **不接受任何入参**：端点只回答「我是谁、我有什么规则」，顺带给几条固定问题演示效果。任意 `(action, resource)` 查询等于给策略语言开后门，明确不做。
- 加载失败时页面只说「没加载出来，暂时无法判断」，与「联邦可写目录」的 `fedRootsState` 同一套三态（`loading | ok | error`）。

## API

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/capability/me` | — | `{principal: {kind, name}, rules: [{action, resource, scope, source}], decisions: [{action, resource, verdict}]}`；只读，忽略 query 入参 |
| POST | `/api/auth/password` | `{current, new}` | `{ok: true, relogin: true}` |
| GET | `/api/settings/inbox` | — | `{enabled, dirs, defaults, home}` |
| POST | `/api/settings/inbox` | `{enabled, dirs[]}` | `{ok: true, enabled, dirs}` |
| GET | `/api/settings/brand` | — | `{name}` |
| POST | `/api/settings/brand` | `{name}` | `{ok: true, name}` |
| GET | `/api/tasks/nodes` | — | `{nodes[], modelProbeTimeoutSec}`；`?modelStatus=1` 时节点带 `modelStatus/usableModels` |
| POST | `/api/tasks/nodes/<node>/probe` | `{models?: [...], timeout?: 5–600}` | `{node, queued, models, timeoutSec}`；非法 timeout 400 |
| GET | `/api/settings/federation` | — | `{token, remotes[], machines[], fileMachines[], discoveredApps[], roots[], maxRoots, allowAllWrite}` |
| POST | `/api/settings/federation/token` | `{token}` | `{ok, token}`；空串即关闭联邦 |
| POST | `/api/settings/federation/remotes` | `{remotes: [{id, name, base, token?, terminal?, files?, filesWrite?, apps?, maxRunning?}]}` | `{ok, remotes[], machines[]}`；`maxRunning`（批次 P）= 该执行点的并发 running 上限，整数 ≥0，`0`=不限，缺省继承 `taskMaxRunning` |
| POST | `/api/settings/federation/roots` | `{roots: ["E:\\共享\\给中枢"]}` | `{ok, roots[], maxRoots}`；数组即全量替换，`[]` = 联邦转发写一律 403 |
| GET | `/api/settings/federation/update-status[?id=]` | — | `{hubBuild, hubUpdate, hubUpdateStale, hubUpdateReason, members[]}`；成员行含 `delta`/`nodes`，详情含 `status` |
| POST | `/api/settings/federation/update-all` | `{}` 或 `{ids: [...]}` | `{build, results[], skipped[], hubUpdateStale, hubUpdateReason}`；逐台失败不阻断 |
| GET | `/api/settings/agent-nodes` | — | `{nodes[], local, machines[]}`；条目含 `name/url/via/remote/models/model/maxRunning/tokenSet`，不含令牌明文；`local=null` 表示本机执行点未启用 |
| POST | `/api/settings/agent-nodes` | `{name, url, token?, via?, remote?, models?, model?, maxRunning?}` | `{ok, node}`；新建，重名 409 |
| PUT/PATCH | `/api/settings/agent-nodes/<name>` | 同上，字段可部分更新 | `{ok, node}`；`token` 空/未传保留旧值，不存在 404 |
| DELETE | `/api/settings/agent-nodes/<name>` | — | `{ok}`；不存在 404 |
| POST | `/api/settings/agent-nodes/test` | `{name}` 或 `{name?, url, token?, via?, remote?}` | `{ok, models[], defaultModel, modelCount, os, shells[], defaultCwd, error}`；连通失败也返回 HTTP 200 的结构化结果 |
| GET | `/api/settings/devices` | — | `{devices: [{id, name, scopes, createdAt, lastUsedAt, lastIp}]}` |
| POST | `/api/settings/devices/revoke` | `{id}` | `{ok: true, devices[]}`；不存在 404 |
| GET | `/api/settings/agent-tokens` | — | `{tokens: [{id, name, scopes, createdAt}]}`；绝不含 hash 或明文 |
| POST | `/api/settings/agent-tokens` | `{name, scopes?}` | `{id, token, name, scopes}`；`token` 明文只在这一次响应出现 |
| DELETE | `/api/settings/agent-tokens/<id>` | — | `{ok: true}`；不存在 404 |
| GET | `/api/settings/agent-nodes` | — | `{local?, nodes[], machines[]}`；远端节点只回 `tokenSet` |
| POST | `/api/settings/agent-nodes` | `{name, url, token?, via?, remote?, models?, model?, maxRunning?}` | `{ok, node}`；名称重复/保留名 409 |
| POST | `/api/settings/agent-nodes/test` | `{name}` 或完整连接参数 | `{ok, models[], defaultModel, modelCount, os, shells[], defaultCwd, error}`；健康探测总等待 8 秒 |
| PUT/PATCH | `/api/settings/agent-nodes/<name>` | 部分字段 | `{ok, node}`；令牌留空保留原值 |
| DELETE | `/api/settings/agent-nodes/<name>` | — | `{ok: true}` |
| POST | `/api/settings/agent-nodes/deploy` | `{hostId, name?, port?, syncKimiConfig?, installKimi?}` | `202 {jobId}`；同主机重复作业 409 |
| GET | `/api/settings/agent-nodes/deploy/<jobId>` | — | `{state, steps[], nodeName, error}`；不存在/过期 404 |
| GET | `/api/settings/uploadTargets` | — | `{targets: [{id, name, path}], builtinId: "phone"}` |
| POST | `/api/settings/uploadTargets` | `{targets: [{id?, name, path}]}` | `{ok: true, targets[], builtinId}` |

错误：密码接口 `400` 太短/过长、`403` 当前密码错误、`401` 未登录；收件箱接口目录不存在返回 `400`，最多 20 个目录。

联邦设置的校验：令牌需 8-64 位字母/数字/`-`/`_`；远端最多 20 台；`id` 需 1-20 位小写字母/数字/`-`/`_` 且不重复；名称 1-24 字符；`base` 须以 `http://` 或 `https://` 开头；`token` ≤128 字符；`terminal`/`files`/`filesWrite` 须布尔；`apps` ≤20 个非空短字符串（`["*"]` 表示全收）；`maxRunning`（批次 P，可省略）须为整数 ≥0（`0`=不限，缺省继承 `taskMaxRunning`），非整数/负数 → 400 且不落盘。

执行点设置校验：`name` 1–24 字、不能含控制字符、不能使用本机保留名 `local` 且不重名（重名/保留名 409）；`url` 必须是完整 `http://` 或 `https://` URL；`via` 非空时必须命中当前 SSH 主机库的 id 或名称；`remote` 非空时必须为 `host:port`（端口 1–65535）；`maxRunning` 为整数 ≥0 或空（`0`=不限，空=继承 `taskMaxRunning`）；`token` 可选字符串；`models` 为字符串数组。更新时未传字段保留原值，`token` 空或未传也保留旧令牌。测试端点复用 `agent_nodes.nodeRequest` 与 SSH 隧道，`/health` 请求只发一次，总等待上限 8 秒（含 SSH 建隧道时间）；连接异常、HTTP 非 200 或总超时均返回 `ok:false` 和中文/脱敏后的 `error`，不产生 500。

可写目录的校验（`POST /api/settings/federation/roots`）：`roots` 非数组 400；超过 20 项 400（整个请求拒绝，不做部分写入）；每项须为非空字符串且 `normalizePath()` 能归一化出绝对路径，否则 400 并在 `error` 里指出「第 N 项」与原始值；路径存在但不是目录（文件当根）400；路径不存在放行；重复项按归一化结果去重。

上传目标的校验（`modules/settings.py`）：`targets` 非数组 400；自定义超过 19 个（内置 1 + 自定义 19 = 上限 20）400；`id` 非 `^[a-z0-9_-]{1,20}$` 或重复 400；名称非 1-24 字符、含 `< > " '` 或换行、重名 400；目录须为存在的绝对路径且 ≤500 字符 400。载荷里 `id=phone` 的条目被忽略（内置目标由服务端提供）。这些接口只认网页会话，设备令牌/智能体令牌不可用。

智能体令牌的校验（`modules/agent_tokens.py`）：`name` 非 1-24 字符、含 `< > " '` 或换行、与现有令牌重名 → 400；`scopes` 只接受省略（全权）/ `["upload","share"]` / `["share"]` 三档，其它组合 400 并在 `error` 里列出可选；令牌数量不设上限；吊销不存在的 id 404；**吊销最后一条全权令牌 400**（缺省 `scopes` 或显式含 `full` 即全权）。写操作落审计 `agent.token.created` / `agent.token.revoked`（记令牌名与权限档）；`config.setAgentTokens()` 原子写回并失效缓存，吊销/签发下一个请求即热生效。

## 主管绑定自查与注册

智能体令牌可查询或自助绑定主管；这两条端点走 `X-Agent-Token`，不依赖网页会话：

```text
GET /api/agent/lead
→ {"lead": {"id","name","project","kind","parent","status"}}   绑定有效主管
→ {"lead": null}                                              未绑定
→ {"lead": null, "danglingLead": "ld_deadbeef"}                绑定悬空

POST /api/agent/lead  {"name": "Muse", "project": "课题"}
→ 201 {"lead": 记录, "claimed": 0, "clearedDangling": "ld_deadbeef"}   悬空恢复
→ 201 {"lead": 记录, "claimed": 0}                                       普通首次注册
→ 200 {"lead": 记录}                                                       已绑定且同名
```

- 仅全权智能体令牌可注册；受限令牌返回 `403 {"error":"令牌无此权限","need":"full"}`，联邦/设备令牌仍返回原有 403；
- 悬空绑定时先清理失效 `lead` 并审计 `lead.token.unbound`（detail 含 `reason=dangling`），再按首次注册规则创建并绑定新主管；
- 注册成功认领该令牌此前的无归属任务，`claimed` 为认领条数；有效绑定的同名注册仍为幂等 200，换名或与现有非 retired 主管重名仍为 409；
- 任务创建门禁保持原语义：悬空绑定在注册恢复前仍返回 403，不静默放行。

## 实现

- 密码存放在目标机 `config.json` 的 `password` 字段；`config.setPassword()` 原子写回。
- 收件箱开关为 `inboxEnabled`（缺省 `false`），目录为 `inboxDirs`；`config.setInboxSettings()` 原子写回并失效配置缓存。
- 品牌名为 `brandName`（缺省 `Deskport`）；`config.setBrandName()` 原子写回，页面渲染时注入 `<meta name="wp-brand">`，manifest 动态生成。
- 模型探测超时为 `modelProbeTimeoutSec`（缺省 30，5–600 秒）；`config.getModelProbeTimeoutSec()` 统一读取，`modules/model_availability.py` 按“探测超时 + 5 秒”计算工作项预检时限。超时状态在节点侧只缓存 60 秒，明确失败仍缓存 24 小时；`reason` 与 `retryAfterSec` 随 `/health`、`/api/tasks/nodes?modelStatus=1` 和错误响应透出。
- 任务并发上限（批次 P，按执行点各自计数）：`config.taskMaxRunning`（缺省 `8`，`0`=不限）是**未声明执行点的缺省值**；每个执行点可用自己的 `maxRunning` 覆盖——`agentNodes[].maxRunning`（远端 node，手改 `config.json`）、`remotes[].maxRunning`（联邦成员，随远端列表保存时校验：整数 ≥0，非法 400 且不落盘）、本机执行点 `localAgentNodeMaxRunning`（`localAgentNodePort` 启用时生效）。建任务只数目标执行点自己的 running 数：满了返回 429，payload 带 `node`/`limit`/`running`/`holders`（`holders` 只列该执行点）；`GET /api/tasks` 回 `nodes[]`（各执行点 `{name, running, limit}`）与 `countScope`（`per-node` 起头）。手改配置写成非法值时按「未声明」处理（继承缺省），不会把执行点整个禁用；解析入口是 `modules/tasks_runner.py` 的 `limitFor(node)`（名字经 `task_node.normalize()` 归一，`host`/旧别名换写法绕不过上限）。
- 执行点：`config.getAgentNodes()` / `setAgentNodes()` 管理远端 node 注册表；写入保留其他配置键、原子落盘并失效缓存，下一次读取热生效。设置 API 的读模型统一经 `_publicAgentNode()` 去掉 `token`，只返回 `tokenSet:bool`；新增/更新/删除后立即 `sensitive_values.invalidate()`，新令牌当次即进入事件脱敏注册表。测试错误会先替换当前节点令牌，再走统一敏感值脱敏。`authGuard` 仅对 `/api/settings/agent-nodes*` 额外放行全权智能体令牌，受限令牌 403，其余设置管理面仍只认网页会话。
- 公开接入手册：`GET /api/agent/handbook`（`modules/agent_handbook.py`）**不在鉴权守卫内**，正文来自 `docs/agent-handbook.md`，运行时替换 `{{BASE}}`（`baseUrl()`：`scheme://host`，`trustProxyProto` 打开时按受信的 `X-Forwarded-Proto` 修正 scheme，Host 头一律不采信）、`{{VERSION}}`（构建号）与 `{{LAN_LINE}}`（配了 `lanAddress` 才有的「局域网直连」行）；`?format=json` 返回 `{version, base, markdown}`。开关 `handbookEnabled` 缺省 `true`（`config.isHandbookEnabled()`），显式 `false` 时 404。公开正文里不放令牌、指纹字段、主机名或本机路径。
- 公开工具箱：`GET /api/agent/tools`、`GET /api/agent/tools/<name>` 与整包 `GET /api/agent/skill.zip`（`modules/agent_tools.py`）同样**不在鉴权守卫内**，单文件白名单四个文件（`deskport.py` / `driver.py` / `driver.example.json` / `COLLABORATION.md`，源在 `.agents/skills/deskport/`，不复制）；整包六个条目实时组装（四个工具 + 按请求替换占位符的 `SKILL.md` + 生成的 `.deskport.json`，不含令牌），技能名写死 `deskport`。与手册**共用** `handbookEnabled` 开关——工具箱入口写在手册里，独立开关只会造出「手册关了、工具还公开」的半开状态。凭据安全由 `tests/test_agent_tools.py` 与 `tests/test_agent_skill_zip.py` 正则扫描公开内容把关。
- 登录设备在 `modules/device_auth.py`：令牌只存 SHA-256，落在 `%APPDATA%\<stateDir>\devices.json`（**不进** `config.json`），mtime 缓存热读 + 原子写；与 `agentTokens` 同走 `agentFromRequest` 一个鉴权入口，设备令牌默认只有 `upload` scope。同设备名重登 = 换新令牌、旧令牌即刻失效；设备上限 20 台。`lastUsedAt`/`lastIp` 同秒节流回写，不逐次写盘。签发、自吊销、管理面吊销都落审计（`device.login` / `device.logout` / `device.revoke`）。
- 智能体令牌在 `modules/agent_tokens.py`：管理面（GET/POST/DELETE `/api/settings/agent-tokens`）走网页会话，与设置页其他卡片一致；智能体/设备令牌打这些接口一律 401（`authGuard` 只对 `/api/agent/*`、`/api/tasks*`、`/api/worklines` 开放令牌通道）。明文 `secrets.token_urlsafe(32)` 只在 POST 响应出现一次，落盘的只有 `tokenHash`（SHA-256，`agent_api.tokenHash`）；列表视图 `_public()` 只给 `{id, name, scopes, createdAt}`。三档权限与 `agent_api.agentHasScope` 同语义：缺省 `scopes` = 全权（向后兼容手改配置的老令牌），显式只认 `["upload","share"]` / `["share"]`。令牌数量不设上限；吊销保护：`_isFull()` 识别全权令牌，只剩一条时拒绝删。审计 `agent.token.created` / `agent.token.revoked`。
- 执行点：`config.getAgentNodes()` / `setAgentNodes()` 原子维护 `agentNodes[]`；设置面网页会话与全权令牌可访问，受限令牌 403。`modules/agent_node_deploy.py` 在守护线程中执行部署，`OrderedDict` 保留最近 20 个作业；登记前先做直连/SSH 隧道健康探测，成功后才写配置。`modules/agent_nodes.py` 的 `nodeRequest(..., retry=False)` 为设置页探测提供 8 秒总上限。
- 上传目标：内置 `phone` 读 `phoneUploadDir`（缺省 `<fallbackDir>\手机上传`，并自动并入 `inboxDirs`）；自定义存 `config.json` 的 `uploadTargets[]`，`config.getUploadTargets()` 合并后返回（非法条目静默跳过）。`path` 只留服务端——下发 App 的 `GET /api/agent/upload/targets` 与 `device/login` 响应只给 `id` + `name`，路径不出网。
- 多机联邦：`config.getFederationToken()` / `setFederationToken()`、`config.getRemotes()` / `setRemotes()`；`remotes[].token` 必须等于远端 `config.json` 的 `federationToken`。联邦请求带 `X-Deskport-Token`，`authGuard` 第一道就放行（不依赖 cookie，因此没有 CSRF 面）；该令牌同时经智能体令牌通道按 `full` 放行（`/api/agent/*`、`/api/tasks*`，2026-11-13 批次 FD）——拿到联邦令牌等于拿到那台机器的完整控制权（含任意命令执行），请只发给自己的 Deskport 实例，泄露即更换（留空 = 关闭联邦）。`terminal` 缺省 `true`、`files` 缺省 `false`（浏览成员文件比接终端更敏感）、`filesWrite` 缺省 `false`（写成员文件再敏感一层；`files=true` 仍只读）、`apps` 缺省 `[]`（`["*"]` 全收）。`GET` 响应里的 `machines` / `fileMachines` / `discoveredApps` 是给设置页下拉与白名单提示用的派生视图；`fileMachines` 每项带 `{id, name, filesWrite}`（本机恒 `true`），文件页据此决定横幅与写操作是否可用。成员端的 `federationRoots`（写根白名单，空 = 带 `X-Deskport-From` 的联邦转发写一律 403）由 `config.load()['federationRoots']` 直读 + `config.setFederationRoots()` 维护，生效值取 `modules/federation/write.roots()`（归一化、去重、截断），设置页入口是 `POST /api/settings/federation/roots`（`GET /api/settings/federation` 的 `roots` 返回同一个生效值；同接口带 `{"allowAll": true}` 可一键开启「完全文件访问」，此时根白名单不生效，见 federation-files.md §1.1）；`federationUploadMaxMB`（缺省 2048）仍直接写在成员机 `config.json`。详见 [federation-files.md](federation-files.md)。
- `getInboxDirs()`：开关关闭返回空；开启且显式配置目录时只返回存在的目录；开启且目录为空时调用 `defaultInboxDirs()` 返回软件默认目录。
- Flask `secret_key` 由密码派生；改密时同步更新，旧会话签名立即失效。

## 安全说明

- 单用户，不提供用户名；登录失败有 5 次/60 秒限速（`auth.py`）。
- 设备登录同样限速（`device_auth.py`）：每 IP 60 秒内失败 ≥5 次拒绝到窗口滚出，全局 10 分钟内失败 ≥20 次锁定 10 分钟（锁定期统一 429，落审计 `device.lockout`）；网页登录计数独立，不受设备登录锁定影响。
- 密码只在本机校验，不出网。
- 执行点令牌只保存在服务端 `config.json` 的 `agentNodes[].token`；GET/新建/更新响应、设置页与测试错误均不回显明文。页面编辑时令牌留空保留旧值；需要轮换时显式填写新令牌。
- 通过 HTTP 明文传输时密码可被同网段嗅探；如需更强，请在前面加 HTTPS 反向代理。