# 联邦更新分发（本机 → 成员，含自动重启）

状态：2026-11-17（`batch/fed-update`）。主人问「能不能远程通知联邦自动更新
和重启」，实现成：**中枢把当前这一版代码推给成员，成员自己备份、覆盖、
重启，起不来自动回滚**；成员也可以从 `updateSource`（GitHub zipball 直链
或任意 zip 地址）自拉，落盘逻辑同一套。

## 1. 两条路，同一套落盘

```
中枢推送   设置页「推送本机版本」或「推送到全部可达成员」
           → POST /api/settings/federation/update-remote {id}
             或 POST /api/settings/federation/update-all
           → 中枢把**自己运行中的安装目录**打成 zip（含 _manifest.json 与 update-summary.json）
           → POST <成员>/api/federation/update（multipart + 成员令牌）
           → 成员交给 tools/fed_apply.py（脱离进程）

成员自拉   POST /api/federation/update {source: "https://…/main.zip"}
           → 成员下载 → 同一套落盘
```

> 本机到 GitHub 目前不通（直连 timed out，要代理），所以默认走中枢推送；
> `source` 只解决「成员自己能上网、或内网有包服务器」的场景。

## 2. 成员端开关（缺省关）

```json
{ "federationUpdate": true, "updateSource": "" }
```

设置页「联邦更新」卡片写的就是这两个键（`POST /api/settings/federation/update-config`）。
**缺省 false**：默认收包 = 默认被远程改代码，不能是缺省行为。没开时中枢推送
会收到 403，文案点名是 `federationUpdate` 这一层。

## 3. 包里有什么（白名单，不是排除法扫全盘）

进包：`app.py` `auth.py` `config.py` `sessiond.py` `watchdog.py` `*.vbs`
`pyproject.toml` `uv.lock` `update-summary.json` + `modules/` `frontend/` `agent_node/` `tools/` `sdk/`。

永不进包、也永不覆盖：`config.json`、`.agent-token`、`.deploy-version`、
`.venv`、`.git`、`logs/`、`*.log`、`__pycache__`、`.pytest*`、`.deploy-backup`。

包内 `_manifest.json` 记 `build`、`commit`、`codeRev`、`dirty` 与每个文件的 sha256；
中枢按构建号、代码版本和摘要缓存（`stateDir/fed-update/bundle-<build>-<codeRev>.zip`），
同一构建且代码版本、摘要未变不重打。包内 `update-summary.json.build` 始终等于
`_manifest.json.build`；若源摘要未绑定或绑定旧构建，包内保留 `summaryBuild` 原声明与
`summaryStale`/`summaryReason`，明确标记这份说明已过期。

## 4. 落盘与重启（tools/fed_apply.py）

1. 校验 `_manifest.json` 的 build 与请求一致（中枢另用 zip 的 sha256 校验传输）；
2. 备份将被覆盖的文件到 `stateDir/fed-update/backup-<时间戳>/`；
3. 解到 `staging-<build>/` 再逐个 `os.replace` 覆盖——半路失败不会留半新半旧的
   `modules/`；
4. 把 manifest 的 `build` / `commit` / `dirty` 写成 JSON 格式的 `.deploy-version`
   （`/api/version` 的构建号与代码版本来源；该文件本身不进包）；
5. 重启（tools/fed_restart.py）：Windows 按原路径 **watchdog 活着**
   （30s 轮询会拉起 web）→ 杀掉旧 web 等它拉起，否则调 `start-hidden.vbs`；
   Linux 优先 systemd（从旧进程 cgroup 识别 unit，user/system 分档
   `systemctl restart`），macOS 优先 launchd（LaunchAgents plist 指向本
   安装目录则 `launchctl kickstart -k`），其余 POSIX 用 setsid/nohup 语义
   自拉起旧进程原命令；都失败 → 只落盘，状态写「请手动重启」。回滚复用
   首次捕获的重启计划（同一 unit/label/自拉 pid），不与新进程抢端口；
6. 健康检查 `http://127.0.0.1:<port>/api/auth/status`，150s 没回来 →
   **还原备份 + 再重启一次**，状态 `rolled-back`。

状态一直写在 `stateDir/fed-update/status.json`（`running` / `applied` / `done` /
`failed` / `rolled-back`，带 `step` 与 `message`），中枢轮询它显示进度。

## 5. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/federation/update/info` | 成员自述：`{enabled, build, commit, codeRev, dirty, installDir, canApply, maxBundleMB, applied, pending}` |
| GET | `/api/federation/update/status` | 成员最近一次落盘状态（含 `build`/`commit`/`codeRev`/`dirty`/`enabled`/`state`/`pending`） |
| POST | `/api/federation/update` | 收包（`file`+`build`+`sha256`+摘要字段）或自拉（`source`）→ 202（忙时 `deferred: true`） |
| POST | `/api/settings/federation/update-config` | 本机开关与自拉源 |
| GET | `/api/settings/federation/update-status[?id=]` | 中枢看板：`hubBuild`/`hubCommit`/`hubCodeRev`/`hubDirty` + `hubUpdate` + `hubUpdateStale`/`hubUpdateReason` + 各成员构建号/代码版本/`applied`/开关/`delta`/`nodes`/比较结果；带 `id` 时另回最近落盘 `status` |
| POST | `/api/settings/federation/update-remote` | 中枢推送（`{id}`）→ 后台任务执行、立即 202 `{accepted, async, alreadyRunning, pushState: pending, update, hubUpdateStale/hubUpdateReason}`，进度查 update-status 落盘状态 |
| POST | `/api/settings/federation/update-all` | 批量推送（`{}` 全部，或 `{ids: [...]}` 选择）→ 后台任务执行、立即 202 `{accepted, async, alreadyRunning, build, commit, codeRev, dirty, members, hubUpdateStale, hubUpdateReason}`，逐台结果查 update-status |

鉴权：中枢带成员令牌（`X-Deskport-Token`）+ `X-Deskport-From`；成员侧不需要
网页登录态。审计：`settings.federation.update`、`files.federation.update`。

### 5.1 代码版本比较

看板以 `codeRev`（git commit，dirty 时追加 `-dirty`）为权威标识：

- 双方都有代码版本且相同：`relation=same`；构建戳不同时明确显示“同代码（构建戳不同）”。
- 双方都有代码版本且不同：`relation=behind` / `ahead` / `different`；仅当双方构建戳都是
  `yyyyMMdd-HHmmss` 时按发布先后提示落后/领先，否则显示“先后未知”。
- 旧成员没有 commit：回退比较 `build`，显示“按构建戳”，不会把构建号一致等同于代码一致。
- 成员请求失败：`relation=unreachable`，保留具体错误原因。

`delta` 采用同一规则：双方都有 `codeRev` 时 `compareBy=codeRev`，由 `codeRevMatch`
决定是否需更新；否则 `compareBy=build`，由 `buildMatch` 降级判断。`versionMatch`
是当前采用规则的比较结果，`needsUpdate` 只在版本不同或摘要不同时为 `true`。
因此同代码不同构建戳不会显示“需更新”。

设置页“这次更新带给它”只在代码版本不同，或旧成员回退到构建号不同时显示；同代码不同构建戳不提示代码更新。

## 6. 更新摘要与轻重缓急（批次 UPDATE-NOTES）

每次更新必须携带 `update-summary.json`（随包分发 + 推送表单字段），
回答三件事——**缺什么**（`title`/`summary`/`changes`）、**多急**
（`urgency`：`critical`/`normal`/`optional`）、**断什么**
（`restart`：`web-only` 终端会话不断 / `full`）。`tools/check_update_summary.py`
是部署门禁：摘要缺失或格式不对，deploy 直接失败——没有「这次更新是啥」
的说明，就不许上线。

**build 绑定**：`update-summary.json.build` 可选，但部署门禁缺省时明确打印
「未绑定 build」。传入 `expected-build` 时缺省或不一致都失败。仓库模板可为空，
`deploy.ps1` 同步后把本次 `.deploy-version` 的同一构建号写入安装目录摘要。
运行时 `currentSummary()` 的 `build` 是当前 `meta.BUILD`，`summaryBuild` 保留
文件原声明；缺失或不一致时 `summaryStale=true` 并给出 `summaryReason`。
`update-status` 将它们暴露为 `hubUpdateStale`/`hubUpdateReason`。**过期摘要不阻断
推送**：响应、确认框和看板都显示警告，包内摘要也带过期标记，避免静默使用旧标题。

**忙时缓应用**：成员有**在飞回合**（status=running 且有活客户端，口径同部署
排空 `task_drain`）时，`urgency != critical` 的更新只存包（`incoming.zip`）、
状态记 `waiting-idle`，每 15s 看一眼、空闲后自动应用（最多等 6 小时，超时报
失败不丢包）；web 中途重启由 register 时 `resumeIfWaiting` 接回。`critical`
是唯一打断忙时任务的级别。**不要用内存 `runningCount` 判忙**：崩溃/被杀的
执行会话会留下陈旧条目，让它永远 >0（反馈 f5f8cb8e：i7 两次推送都卡在等空闲）。
设置页推送前显示摘要与急缓徽标，推送确认带说明——轻重缓急在决策点可见。

### 6.1 批量推送与并发

`POST /api/settings/federation/update-all` 立即 202 受理，后台任务处理
`remotes[]` 中可达且成员端 `federationUpdate=true` 的机器（打包与退避重试
不堵请求线程）。不可达、未开启的记入落盘状态；正在推送的成员不会重复
并发推送。单台失败不阻断后续成员；进度与逐台结果查
`GET /api/agent/federation/update-status`（或设置页看板）的落盘状态，
summary 分类含 done/applying/pending/deferred/offline/failed/skipped/unknown（pending 为已受理未推/排队，deferred 为成员忙缓应用）。

响应契约：

```json
{
  "build": "20261219-120000",
  "commit": "0123456789abcdef0123456789abcdef01234567",
  "codeRev": "0123456789abcdef0123456789abcdef01234567",
  "dirty": false,
  "hubUpdateStale": false,
  "hubUpdateReason": "",
  "results": [{"id": "b", "name": "B 机", "ok": true, "error": null,
               "member": {"accepted": true, "deferred": true}, "update": {"title": "…"}}],
  "skipped": [{"id": "c", "name": "C 机", "reason": "成员不可达: …", "code": "unreachable"}]
}
```

鉴权与 `update-remote` 相同：网页会话或本机全权联邦令牌。每台实际推送写
`settings.federation.update` 审计，整批写 `settings.federation.update-all` 汇总。

### 6.2 看板字段

`update-status` 的每个成员行保留 `id/name/build/enabled/applied/error`，并增加：

- `commit`/`codeRev`/`dirty`/`relation`/`relationLabel`：代码版本与比较结论；
- `delta`：`hubBuild`/`memberBuild`/`buildMatch`、`hubCodeRev`/`memberCodeRev`/
  `codeRevMatch`/`compareBy`/`versionMatch`、hub 与成员的 `title`/`urgency`、
  `appliedBuild`/`appliedTitle`/`appliedUrgency`、`summaryMatch`、`needsUpdate`；
- `nodes`：best-effort 读成员 `/api/tasks/nodes?modelStatus=1`，每项含
  `name/kind/via/os/health/usable/unavailable`；`health` 是已探测模型的可用性摘要；
- `nodesError`：节点读取失败原因，不回断主响应；成员更新信息本身不可达时不重复请求节点；
- `?id=` 详情继续带 `status`/`statusError`，供单台推送轮询。

设置页「联邦更新」卡片显示过期警告、每台成员的构建/代码版本/更新开关/内部执行点、批量按钮、
逐台成功失败与跳过原因；「多机联邦」远端卡片里的单台推送流程保持可用。

## 7. 已知边界

- **不装依赖**：`pyproject.toml` 变了也只会覆盖文件，不会 `pip install`；
  依赖有变动必须人上去跑一次（包里的 `uv.lock` 只作参照）。
- **不做定时拉取**：`updateSource` 目前只是手动/中枢触发的来源；定时自检
  （每 N 小时比对构建号）是下一批。
- 回滚只回滚「包里出现的文件」，升级时新增文件不回滚（留着不影响旧版运行）。
- 成员所有重启方式都失败时不会重启，只落盘并写明原因。
