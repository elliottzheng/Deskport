# 交接文档

最后更新：2026-12-26（Gemini 终审通过后非阻断清理）
终审基线：`8b0f8db`（GitHub `elliottzheng/Deskport` main，Gemini Neon
自拉核对一致）；本文件随终审非阻断清理一并提交，推送后以
`git log -1` 为准。

## 终态总览

Deskport 联邦已从 pull 拉取演进为成员主动出站的 WS 反向通道 +
官方 CLI 操控面，2026-12-26 经 Gemini 四轮复审 + 终审闭环：

- **联邦 WS**：成员连 Hub `/api/federation/ws`，challenge + Ed25519
  hello 验签，Hub 下行帧逐帧签名（ts+nonce+actor+payload），成员
  钉扎 Hub 公钥验签。task.create / exec.run / task.call（任务 REST
  全量）/ update.offer 均走 WS；离线队列落盘 + ACK 出队
  （at-least-once）；直连票据 1 天、档位 min(票据, actor)。
- **更新推送**：update-all 后台异步有界并发（上限 4），状态落盘
  `push-status.json`，`update-status` 可查，退避重试、离线成员上线
  hello 对账自动补推，成员侧备份 + 健康探测 + 失败自动回滚，
  zip-slip 校验。下载令牌首次兑换后 180 秒宽限、最多 3 次。
- **CLI**：`sdk/deskport_cli.py`（+ `deskport_cli_commands.py`/
  `deskport_cli_envelope.py`）为
  正本，纯标准库；`deskport login <url>` 链接+短码确认换 token
  （token 不过期，撤销删 agentTokens 条目），多 profile 按实例 ID
  认领。覆盖 login/profile/nodes/exec/task 全生命周期/hosts/lead/
  registry/inbox/inbox-wait/exec --async job-*/wi/feedback/sftp/federation（invite/join-out/
  update-all/update-status/remove-member/direct-ticket）/call 直调。
  未进 CLI 只剩 EasyTier 组网 ensure/stop 与 share 本地编排。
  `.agents/skills/deskport/deskport.py` 为冻结退路，不再演进。
- **代码结构**：联邦 17 模块迁入 `modules/federation/` 子包
  （core/ws/ws_hub/client/transport/update/update_board/
  update_push/download/join/member/queue/report/challenge/crypto/
  write/node_health），全量改 import、不留平铺垫片；
  `__init__` 不急切导入防环。判传输种类只走
  `modules.federation.transport.transport_name/is_ws`，分发只走
  `FederationTransport.call/frame_call`。结构/耦合门禁递归扫描
  子包（预算、import 环、锁纪律、私有接缝、pyflakes）。
- **机群页**：WS 成员看连接状态 + hello/nodes.report 上报缓存
  （summary/nodes），通道徽标 WS/pull/本机，同名 pull 合并进 WS
  行、同名两台 WS 各自成行；`fleet.js` 纯函数有
  `tests/js/fleet.test.mjs` 原生单测，模板直接复用
  buildView/diskView/legacyText。

## CI 与门禁

- `.github/workflows/ci.yml`：windows + ubuntu 双平台，job 级
  `PYTHONUTF8: '1'`，3 门禁（structure/frontend/coupling）+ 核心
  19 文件 pytest（219 用例），无 continue-on-error。Windows CI
  已真跑绿（四次复审核实）。
- `.github/workflows/nightly.yml`：每日北京时间 02:17 双平台
  全量 pytest + 门禁，另可 workflow_dispatch 手动触发。
- 本地门禁：`tools/check_structure.py` / `check_frontend.py` /
  `check_coupling.py`，均须 0 errors（warnings 为存量，只减不增）。

## 待 Zheng 拍板 / 运维动作（非代码项）

- **分支保护**：Gemini 终审建议立即开启 GitHub main 的
  `ci / core` 分支保护（required status check）。需 Zheng 在
  GitHub 仓库设置里开启（VM 无 GitHub 凭据，推送经 XMU 中转），
  代码侧无阻断。
- 测试主管 `muse-cli-test` 删不删，等 Zheng 定。

## 部署与推送（运维口径）

- Hub 生产部署：bundle 同步到 Hub 仓库后分离进程跑 `deploy.ps1`
  （exec 会话内直接跑会被杀），部署后 `federation update-all`
  推成员，`update-status` 看收敛。结构门禁拦部署时先看
  deploy.log 尾部。
- GitHub 推送经 XMU（SSH 凭据）中转 `feat/federation-ws:main`，
  推后 `git ls-remote` 复核；Deskport 大更新后同步更新
  deskport 技能（CLI 副本 + 手册）是收尾必做。
- 审阅闭环规矩：整改推送后请 Gemini（Neon、Tasks、自拉 GitHub）
  复审对照上轮报告核闭环；汇报写明 commit 号与完成时间。

## 历史交接

2026-12-25 的主管悬空绑定自助恢复交接已被本文件取代，细节见
git 历史与 `docs/agent-api.md`。

## 2026-12-27 Neon 三批整改收口（分支 `neon-fix-20261227`）

- **第一批（P0-A + P0-B，commit `8c14549`）**：僵尸自动续接分级护栏（`<2h` 正常 / `2-24h` 只读强降 `default` 硬 `deny` / `>24h` 待确认）、`waiting` 不再打 `pausedBy='restart'`、`wakeSource` 跨端透传与 `agent.task.auto_resume` 审计；`fed_apply` `STAGING_KEEP=2` 落地、`agent_node` 日志轮转（10MB×3）、联邦成员停审 `GET 200` 读轮询。
- **第二批及复审修复（P1，commit `5f58c43` + `2a26af1`）**：`waitingReason` 子态、终态冷归档至 `archive/agent_tasks-YYYYMM.json`（冷归档事件日志 A/B 口径待 Zheng 拍板，暂维持元数据归档现状）、自动归档默认关闭（`taskAutoArchiveEnabled=False`）+ 24h 预告与活动清零 + 豁免 fail-closed、跨分页全量 `statusCounts`、`bulkClose` 保护 `running`/`queued` 与无筛选拒绝、`disk_hygiene` 统一清理（`plugins/` 与 `.pre-migration-*.bak` 永不自动删）。
- **第三批（P2，当前提交）**：`>24h` 待确认续接队列 API/CLI（`task-resume-queue`、`task-list --stale`、`task-bulk-close --stale`）；`default` + 项目级安全白名单模板（`task_policy_preset.py`、`policy-presets`，新任务默认 `default` 压降 `auto`，硬 `deny` 与只读续接轮不可绕过）；一站式运维摘要与分层链路自检（`ops_summary.py`、`/api/agent/ops/summary`、`ops-summary`，不把单路径断误报为 Deskport 断连）；`events/stream` 409 客户端退避与上限（`stream_backoff.py`）、WS 单活租约与顶替退避（`ws_lease.py`）、`auth.login` 持久化会话周期与同 IP 无 Cookie 复用告警；同步更新 `docs/agent-api.md`、`docs/agent-kit.md`、`.agents/skills/deskport/SKILL.md` 与本交接文档。
