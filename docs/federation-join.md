# 联邦邀请接入（批次 JOIN）

设备主动加入联邦：hub 生成一次性邀请码，成员敲门入联。拓扑不变——加入只交换
一次「成员地址 + 成员令牌」，之后仍是 hub 每 5 秒拉成员（`modules/federation/core.py`），
成员不记 hub 地址、没有回连通道。

## 1. 流程

```
hub 设置页「邀请加入」  ──生成──▶  邀请码（30 分钟、单次使用、重新生成即吊销）
                                        │  主人把 hub 地址 + 邀请码发给新机器
成员设置页「加入联邦」  ──敲门──▶  POST /api/federation/join（免登录，凭码）
                                        │
hub：验码 → 用「连接来源」当成员地址 → 探测成员 → 并入 remotes[] → 销毁邀请码
```

- 端点注册在 `federation.bindApp`（app.py 是存量超预算文件，不能加行）。
- 豁免登记在 `auth.py` 的 `EXEMPT_PREFIXES`（端点内自验码 + 失败限速 5 次/分钟）。

## 2. 成员地址为什么不让成员自己报

成员机器普遍多网卡（组网虚拟网卡 + 局域网 + 回环），自己报哪个都可能是 hub
回连不到的。敲门连接本身带着 hub 视角正确的来源地址（`request.remote_addr`），
hub 直接采用：`http://<remote_addr>:<成员自报端口>`。

两个必须堵住的坑：

1. **代理劫持**：成员侧出站调用强制 `trust_env=False` 直连。吃了 `HTTP_PROXY`
   的话，hub 看到的来源会变成代理地址。
2. **公网隧道敲门**：成员经 FRP 公网 URL 敲门时，来源是隧道中转地址，hub 回连
   不到成员。探测失败时如实拒绝（502，报「请用 hub 的内网/组网地址加入」），
   **不兜底改走隧道**。邀请码在探测失败时不销毁，改走正确地址后可重试。

## 3. 探测与落盘

- 探测：`GET <成员地址>/api/external-apps`，带成员自报的本机联邦令牌；401 =
  令牌与成员实际配置不一致（单独报错），非 200/超时 = 不可达。
- 已在册成员（同 id）：只刷新地址/名称/令牌，**消费策略（terminal/files/apps/
  maxRunning…）保持 hub 主人的手工配置**；新成员缺省只接终端，文件/应用由
  hub 主人在设置页逐台开启（与手工添加同一缺省口径）。
- 邀请码存储在状态目录 `federation-invite.json`（不进 config.json，不进更新包）；
  hub 重启后邀请码仍在有效期内可继续用。

## 4. 端点清单

| 端点 | 面 | 鉴权 | 作用 |
| --- | --- | --- | --- |
| `POST /api/federation/join` | hub | 免登录（凭邀请码） | 敲门验码 → 探测 → 并入 remotes |
| `GET /api/settings/federation/invite` | hub/通用 | 网页会话 | 查看当前有效邀请码 |
| `POST /api/settings/federation/invite` | hub/通用 | 网页会话 | 生成（`{}`）/吊销（`{"revoke":true}`） |
| `POST /api/settings/federation/join` | 成员 | 网页会话 | 本机后端代主人向 hub 敲门并转述结果 |

成员侧 `join` 出站调用同样 `trust_env=False`；端口取主人实际访问本机的端口
（`request.host`），它没带端口时退回 `config.port`。

## 5. 测试

`tests/test_federation_join.py`：邀请码生命周期与一次性、坏码/过期/载荷校验、
探测失败不销毁邀请码与不兜底、已注册成员保策略刷新、探测的 401/不可达区分、
敲门限速、成员侧转述与令牌前置校验。

## WS 传输加入（2026-12-26 接线）
- 成员敲门可带 `transport:"ws"` + `publicKey`（Ed25519, b64u）：Hub 不做回连探测，
  把公钥与 transport 登记进 remotes[]，回 `hubPublic` 供成员钉扎。
- 成员随后主动连 `GET /api/federation/ws`（免 Cookie，hello 帧签名鉴权）：
  Hub 先下发一次性 challenge，成员 hello 全字段签名，验签后信封多路复用。
- 成员侧 joinOut 缺省走 ws（不再要求本机联邦令牌），`transport:"pull"` 为旧路径。
- 本机 identity 记 hubBase/memberId 后，启动时自动后台连 Hub（心跳/重连）。
- 成员侧 handler 已接线：task.create（payload 白名单）/ exec.run（须 scope
  exec=write），Hub 按 transport 分发（WS 成员走反向通道，pull 成员不变）。
- 共享范围缺省保守：tasks=write、exec/files=none、terminal 关、update 开；
  成员主人在本机 identity 的 scope 开启（如 exec=write），actor 档缺省
  hub-owner/lead:*/agent-token:* 为 full-scope，未知 actor 拒绝。
- 已登记公钥的成员换钥被拒（409），须主人删成员后重新加入，防邀请码劫持。
- 全权主管令牌可调 `POST /api/agent/federation/invite` 发邀请码、
  `POST /api/agent/federation/join-out` 触发本机加入、
  `POST /api/agent/federation/update-all` 推送成员更新（主人不必手动）。
- 成员客户端用 simple-websocket（正式依赖），跨 Windows/Linux/macOS；
  exec 输出 UTF-8 优先、GBK 回退解码（Windows 中文不乱码）。
- 2026-12-26 真机验证：XMU 以 WS 加入 Hub，exec 下发 scope 封顶 403、
  开 exec=write 后 200 返回输出。


注：update-all 暂只支持 pull 成员；WS 成员会被明确跳过（code=ws_unsupported），反向通道更新未实现。Hub 下行帧全部签名，成员用钉扎公钥验签。
