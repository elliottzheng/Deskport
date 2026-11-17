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

包内 `_manifest.json` 记 `build` 与每个文件的 sha256；中枢按构建号缓存
（`stateDir/fed-update/bundle-<build>.zip`），同一构建不重打。

## 4. 落盘与重启（tools/fed_apply.py）

1. 校验 `_manifest.json` 的 build 与请求一致（中枢另用 zip 的 sha256 校验传输）；
2. 备份将被覆盖的文件到 `stateDir/fed-update/backup-<时间戳>/`；
3. 解到 `staging-<build>/` 再逐个 `os.replace` 覆盖——半路失败不会留半新半旧的
   `modules/`；
4. 写 `.deploy-version = <build>`（`/api/version` 的构建号来源）；
5. 重启，按顺序：**watchdog 活着**（30s 轮询会拉起 web）→ 杀掉旧 web 等它拉起；
   否则调 `start-hidden.vbs`；两者都没有 → 只落盘，状态写「请手动重启」；
6. 健康检查 `http://127.0.0.1:<port>/api/auth/status`，150s 没回来 →
   **还原备份 + 再重启一次**，状态 `rolled-back`。

状态一直写在 `stateDir/fed-update/status.json`（`running` / `applied` / `done` /
`failed` / `rolled-back`，带 `step` 与 `message`），中枢轮询它显示进度。

## 5. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/federation/update/info` | 成员自述：`{enabled, build, installDir, canApply, maxBundleMB}` |
| GET | `/api/federation/update/status` | 成员最近一次落盘状态（含 `build`/`enabled`） |
| POST | `/api/federation/update` | 收包（`file`+`build`+`sha256`）或自拉（`source`）→ 202 |
| POST | `/api/settings/federation/update-config` | 本机开关与自拉源 |
| GET | `/api/settings/federation/update-status[?id=]` | 中枢看板：`hubBuild` + 各成员构建号/开关/状态 |
| POST | `/api/settings/federation/update-remote` | 中枢推送（`{id}`）→ 成员 202 原样回传 |

鉴权：中枢带成员令牌（`X-Deskport-Token`）+ `X-Deskport-From`；成员侧不需要
网页登录态。审计：`settings.federation.update`、`files.federation.update`。

## 6. 已知边界

- **不装依赖**：`pyproject.toml` 变了也只会覆盖文件，不会 `pip install`；
  依赖有变动必须人上去跑一次（包里的 `uv.lock` 只作参照）。
- **不做定时拉取**：`updateSource` 目前只是手动/中枢触发的来源；定时自检
  （每 N 小时比对构建号）是下一批。
- 回滚只回滚「包里出现的文件」，升级时新增文件不回滚（留着不影响旧版运行）。
- 成员没有 watchdog 也没有 `start-*.vbs` 时不会重启，只落盘并写明原因。
