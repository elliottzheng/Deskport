# 联邦 WS 与 CLI（2026-12-26）

## 联邦 WS 反向通道
成员主动出站连 Hub `/api/federation/ws`，不需要入站可见性。
鉴权：Hub 下发一次性 challenge（60 秒、用后即焚），成员 hello 全字段
Ed25519 签名，Hub 用登记公钥验签；单位元/小阶公钥一律拒绝。
challenge 池按 IP 限速（modules/federation/challenge.py：单 IP 未用
≤5、60 秒签发 ≤20，IP 取 client_ip 真实地址含受信任反代解析），
全局上限 200 满时 LRU 淘汰最旧未用，不再单来源刷满拒所有人。
成员侧已见 nonce 池上限 4096、超限 LRU 淘汰最旧（其帧 ts 早已出
600 秒时间窗，重放仍被时间窗拦）。
会话 HMAC 评估后不做：下行帧已逐帧 Ed25519 签名（ts+nonce+actor+
payload 全覆盖）+ hello 签名，HMAC 会话密钥只重复同一鉴权语义、
不提供保密性（保密靠 TLS），却要加 hello 协商与双栈兼容面；若将来
帧签名改批量/流式再重估。
信封多路复用：task.create / exec.run 下发，心跳 20 秒（pong 30 秒未回
判定半开死连接、主动断连），断线指数退避重连。
离线时 task.create 排队（TTL 10 分钟，上限 100 条，返回 202 offline_queued），
exec 不排队。普通建任务（POST /api/tasks）统一封 task.create：Hub 预分配
远端 task id 随帧下发，离线 queued 先回该 id，成员重连建卡用同一 id
（at-least-once 重发幂等回原卡），事件镜像随后绑定；续聊/取消等不入队。队列落盘 Hub stateDir（federation-offline-queue.json）：
只允许已登记 member_id 入队、入队前按成员最近 scope 做 check_command
鉴权；下发后等成员 result 帧 ACK 才出队，未 ACK 断连重连重发
（at-least-once）；删成员/吊销令牌清队列。update-all 后台有界并发
推送（线程池上限 4，DESKPORT_UPDATE_PUSH_WORKERS 可调 1–8）。直连票据：外部主管凭 Hub 令牌换 1 天票据直连成员，
有效档 = min(票据档, 成员 actor 档)，吊销经 WS 下发名单。

共享范围（成员声明、双层复核）：缺省 tasks=write、exec/files=none、
terminal 关、update 开。scope.update 只能收紧不能扩权。
观测上报：成员 hello.report 带 summary（构建/服务/磁盘/在跑任务）与
nodes（本机 local/agent 执行点），之后每 3 个心跳发 nodes.report 周期帧
刷新；Hub 清洗封顶后缓存，机群页与 /api/tasks/nodes 消费缓存（健康现查
走 task.call 通道），WS 成员不再走 HTTP 探测。旧成员不发则回落通道现查；
summary/nodes 在既有 report 字段内，签名材料不变、旧 Hub 忽略未知键。

## CLI 登录链接
`deskport login <url>`（必须传 URL）打印登录链接+4 位短码，主人在已登录
浏览器核对短码确认，CLI 轮询换 token+主管+实例 ID（一次性码 5 分钟、
用后即焚）。多 profile 按实例 ID 认领，`--profile` > `DESKPORT_PROFILE`
> 默认，token 按实例隔离。客户端 `sdk/deskport_cli.py`（纯标准库，
Windows/Linux/macOS 通用），配置 `~/.deskport/config.json`（600）。

## 跨平台说明
- 路径：成员 cwd 按成员机 OS 解释；Windows 收到 POSIX 路径且未带 node 时
  接口明确报错不静默查本机。
- 编码：exec 输出 UTF-8 严格解码失败回退 GB18030；命令传输 UTF-8。
- 依赖：成员客户端只用正式依赖 simple-websocket，不依赖 dev 包。
- 文件大小：全通道缺省不限（0=不限），显式配置才限。


Hub 下行帧全部签名，成员用钉扎公钥验签。

CLI 全覆盖子命令：login/profile/nodes/status/hosts/lead/registry、
exec（--timeout 秒，缺省 600；--async 长命令 job，job-status/job-logs/
job-cancel/job-list 跟进）/task/task-list/task-status/task-wait/
task-message/task-close/task-cancel/task-answer/task-result/
task-permission（--allow-once/--deny）、inbox/inbox-wait（原生事件长轮询，
幂等 event_id）/inbox-ack、peer-message（平级消息落对方收件箱，附件
sha256+size 核查）、webhook set/get/delete/test（外部主管 webhook 回调：https+HMAC 签名+重试，payload 带幂等 event_id，收件箱新条目主动推送免长轮询）、
wi-list/wi-show/wi-new <JSON>/wi-decide/wi-cancel、
feedback <text>|--get <id>、sftp-list/get/put/delete/mkdir/rename、
call METHOD PATH [JSON]、
federation invite|join-out|update-all|update-status|remove-member|direct-ticket、
task-watch（--auto-approve 护栏 --deny 正则，缺省只含通用危险动作；
站点私有规则经 --deny 或环境变量 DESKPORT_TASK_WATCH_DENY 配置）。
JSON 参数解析失败直接报位置与示例，不抛 traceback。
统一 JSON envelope（Dot CLI 改进③）：全局 `--json` 或任一子命令
`--json`（flags 一致）时 stdout 只输出一个 versioned envelope——成功
`{"version":1,"ok":true,"data":...}`，失败
`{"version":1,"ok":false,"error":{"code","message"[,"httpStatus"]}}`
（服务端 code 原样透传；部分成功 error 旁带 data）。ok 表示 CLI/API
操作成败，命令退出码/job 状态在 data 里；exec 同步进程退出码仍镜像
命令退出码（超时 124）。非 --json 行为不变（摘要表格/原始 JSON/
一行人话错误）。task-watch --json 逐事件输出 NDJSON envelope。
CLI 正本是
sdk/deskport_cli.py（分发在 sdk/deskport_cli_commands.py，envelope 在
sdk/deskport_cli_envelope.py）；
.agents/skills/deskport/deskport.py 是技能包单文件客户端，冻结为
离线退路、不再新增子命令（driver.py/wi.py 以库方式 import 它，
技能包只发单文件，删除它需先改技能包分发形态）。

## 协议级三项（2026-12-26）
- WS 反向更新：update-all 对 WS 成员下发签名帧 update.offer（build/codeRev/sha256/下载令牌：绑定成员、首次兑换后 180 秒宽限、最多兑换 3 次、原过期为硬上限，断流可同令牌短时重拉），成员出站拉包校验后复用缓应用落盘并回报；纯 WS 成员可被推更新。
- 直连验票：成员 API 接受 `X-Deskport-Ticket` 头，钉扎 Hub 公钥验签+member 绑定+iss/exp+吊销，effectiveTier=min(票据档,actor 档)，read 只读、write/full 可 exec/task。
- 任务 API 走 WS：FederationTaskClient 对 ws 成员把任务 REST 封进 task.call 帧，事件镜像/审批/续聊/取消/关闭语义一致，纯 NAT 成员可当完整任务节点。

## 更新推送可靠性（2026-12-26）
- 推送状态落盘：每成员目标 build/当前 build/state（pending/applying/done/failed/offline）/deferred/attempts/失败原因/时间存 Hub `stateDir/fed-update/push-status.json`；`GET /api/agent/federation/update-status`（全权主管）或 `deskport federation update-status` 可查，pull 成员查询时顺带 info 对账。
- 失败重试：可重试失败（408/429/5xx/推送异常）退避重试至多 3 次（间隔 5/15/45 秒，`DESKPORT_UPDATE_RETRY_DELAYS` 可覆盖）；离线与永久错误（403 未开启等）不重试。Hub 本地忙 409（hubBusy，包未发出）与成员 deferred 严格区分：前者退避重试（至多 12 次）、耗尽记 pending 非 deferred 上线补推，后者才不重推。健康回报已确认 done 后同目标迟到 accepted 不降级；新目标清旧 healthOk/doneAt。
- 离线补推：WS 成员离线记 offline+目标 build，上线 hello 时若目标仍是 Hub 当前 build 且未生效，后台自动补推（缓应用 deferred 不重推）。
- 健康确认：成员 hello 带签名健康回报（build/codeRev/fed_apply 状态）；done 只认回报 build==目标，rolled-back/failed 对账为 failed 并记原因。成员侧 fed_apply 应用前备份、重启后健康探测、失败自动回滚旧包并落盘 health/ok。
- update-all/update-remote 后台异步执行、立即 202 受理（alreadyRunning 表示已有同类任务在跑），进度轮询 update-status；summary 分类：done/applying/deferred/offline/failed/skipped/unknown/total/ok（unknown=从未推送，不算离线）。

## 代码结构与 CI（终态，2026-12-26 终审后）
- 联邦代码在 `modules/federation/` 子包（core/ws/ws_hub/client/
  transport/update/update_board/update_push/download/join/member/
  queue/report/challenge/crypto/write/node_health），无平铺垫片；
  `agent_federation`/`tasks_federation`/`files_federation`/`fleet`
  留顶层。registry 只从 `modules.federation.ws_hub` 取（防回退
  单测 AST 递归扫 `modules/**/*.py`，含 `ws.registry` 属性访问）。
- 判传输种类只走 `transport.transport_name/is_ws`（成员条目或
  transport 字符串均可，缺省/未知归 pull），分发只走
  `FederationTransport.call/frame_call`；全仓不再散写
  `== 'ws'` 分叉。
- CI：`.github/workflows/ci.yml` 双平台（windows/ubuntu）跑
  3 门禁 + 核心 19 文件 pytest，job 级 `PYTHONUTF8: '1'`；
  `nightly.yml` 每日北京时间 02:17 双平台全量 pytest + 门禁。
  Gemini 终审建议开启 GitHub main 的 `ci / core` 分支保护
  （required status check），需仓库管理员在 GitHub 设置开启，
  代码侧无阻断。
- 机群页 `fleet.js` 纯函数（scopeText/canBrowseFiles/buildView/
  diskView/legacyText/fmtPollTime 等）经 `window.WPFleet` 暴露、
  `tests/js/fleet.test.mjs` 单测，`fleet.html` 模板直接复用
  buildView/diskView/legacyText，不再内联等价表达式。
  fmtPollTime 与 common.js 的 fmtTime 口径不同（MM-DD HH:MM、
  空值 ''），故独立命名。
