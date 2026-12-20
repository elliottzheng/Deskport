# 联邦更新分发（本机 → 成员，含自动重启）

状态：2026-11-17（`batch/fed-update`）。主人问「能不能远程通知联邦自动更新
和重启」，实现成：**中枢把当前这一版代码推给成员，成员自己备份、覆盖、
重启，起不来自动回滚**；成员也可以从 `updateSource`（GitHub zipball 直链
或任意 zip 地址）自拉，落盘逻辑同一套。

## 1. 两条路，同一套落盘

```
中枢推送   设置页「推送本机版本」
           → POST /api/settings/federation/update-remote {id}
           → 中枢把**自己运行中的安装目录**打成 zip（含 _manifest.json）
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
`pyproject.toml` `uv.lock` + `modules/` `frontend/` `agent_node/` `tools/` `sdk/`。

永不进包、也永不覆盖：`config.json`、`.agent-token`、`.deploy-version`、
`.venv`、`.git`、`logs/`、`*.log`、`__pycache__`、`.pytest*`、`.deploy-backup`。

包内 `_manifest.json` 记 `build`、`commit`、`codeRev`、`dirty` 与每个文件的 sha256；中枢按构建号和代码版本缓存
（`stateDir/fed-update/bundle-<build>-<codeRev>.zip`），同一构建不重打。

## 4. 落盘与重启（tools/fed_apply.py）

1. 校验 `_manifest.json` 的 build 与请求一致（中枢另用 zip 的 sha256 校验传输）；
2. 备份将被覆盖的文件到 `stateDir/fed-update/backup-<时间戳>/`；
3. 解到 `staging-<build>/` 再逐个 `os.replace` 覆盖——半路失败不会留半新半旧的
   `modules/`；
4. 把 manifest 的 `build` / `commit` / `dirty` 写成 JSON 格式的 `.deploy-version`
   （`/api/version` 的构建号与代码版本来源；该文件本身不进包）；
5. 重启，按顺序：**watchdog 活着**（30s 轮询会拉起 web）→ 杀掉旧 web 等它拉起；
   否则调 `start-hidden.vbs`；两者都没有 → 只落盘，状态写「请手动重启」；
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
| GET | `/api/settings/federation/update-status[?id=]` | 中枢看板：`hubBuild`/`hubCommit`/`hubCodeRev`/`hubDirty` + `hubUpdate` + 各成员构建号/代码版本/`applied`/开关/比较结果/状态 |
| POST | `/api/settings/federation/update-remote` | 中枢推送（`{id}`）→ 成员 202 原样回传，响应带 `update`（本次摘要） |

鉴权：中枢带成员令牌（`X-Deskport-Token`）+ `X-Deskport-From`；成员侧不需要
网页登录态。审计：`settings.federation.update`、`files.federation.update`。

### 5.1 代码版本比较

看板以 `codeRev`（git commit，dirty 时追加 `-dirty`）为权威标识：

- 双方都有代码版本且相同：`relation=same`；构建戳不同时明确显示“同代码（构建戳不同）”。
- 双方都有代码版本且不同：`relation=behind` / `ahead` / `different`；仅当双方构建戳都是
  `yyyyMMdd-HHmmss` 时按发布先后提示落后/领先，否则显示“先后未知”。
- 旧成员没有 commit：回退比较 `build`，显示“按构建戳”，不会把构建号一致等同于代码一致。
- 成员请求失败：`relation=unreachable`，保留具体错误原因。

设置页“这次更新带给它”只在代码版本不同，或旧成员回退到构建号不同时显示；同代码不同构建戳不提示代码更新。

## 6. 更新摘要与轻重缓急（批次 UPDATE-NOTES）

每次更新必须携带 `update-summary.json`（随包分发 + 推送表单字段），
回答三件事——**缺什么**（`title`/`summary`/`changes`）、**多急**
（`urgency`：`critical`/`normal`/`optional`）、**断什么**
（`restart`：`web-only` 终端会话不断 / `full`）。`tools/check_update_summary.py`
是部署门禁：摘要缺失或格式不对，deploy 直接失败——没有「这次更新是啥」
的说明，就不许上线。

**忙时缓应用**：成员有**在飞回合**（status=running 且有活客户端，口径同部署
排空 `task_drain`）时，`urgency != critical` 的更新只存包（`incoming.zip`）、
状态记 `waiting-idle`，每 15s 看一眼、空闲后自动应用（最多等 6 小时，超时报
失败不丢包）；web 中途重启由 register 时 `resumeIfWaiting` 接回。`critical`
是唯一打断忙时任务的级别。**不要用内存 `runningCount` 判忙**：崩溃/被杀的
执行会话会留下陈旧条目，让它永远 >0（反馈 f5f8cb8e：i7 两次推送都卡在等空闲）。
设置页推送前显示摘要与急缓徽标，推送确认带说明——轻重缓急在决策点可见。

## 7. 已知边界

- **不装依赖**：`pyproject.toml` 变了也只会覆盖文件，不会 `pip install`；
  依赖有变动必须人上去跑一次（包里的 `uv.lock` 只作参照）。
- **不做定时拉取**：`updateSource` 目前只是手动/中枢触发的来源；定时自检
  （每 N 小时比对构建号）是下一批。
- 回滚只回滚「包里出现的文件」，升级时新增文件不回滚（留着不影响旧版运行）。
- 成员没有 watchdog 也没有 `start-*.vbs` 时不会重启，只落盘并写明原因。
