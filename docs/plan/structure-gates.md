# 构思：用代码核验结构——从行数预算到内聚/耦合门禁

> 状态：**首片已实施**（2026-11-17，批次 structure-gates）：A1 无环 + C1 锁纪律
> + C5 桩一致性三条零误报规则已落地为 `tools/check_coupling.py`（并入
> check_structure 预检），每条配故意违反 fixture（tests/test_structure_gates.py）。
> A2 分层方向 / A3 扇出 / B1 增长闸 / B2 / B3 / C2 / C3 / C4 / C6 仍未实施。
> 触发事实：NODE-SPLIT 实施当日，`node_front.py` 为蹭 400 行预算来回
> 412→399→412→404→401→407，靠挪代码、压文档字符串"达标"——门禁在度量
> **大小**，实施者在优化**指标**。同日三个真 bug（持锁调 _save 死锁、
> data 目录缺失静默丢盘、do_GET 把 (status, payload) 元组直接 return 导致
> 响应不发）全部由测试首次真正跑到新代码时曝出——"锁纪律""响应必须发出"
> 这类规则同样没有代码核验。
> 文中"已核实"指当日实证；"未核实"指推断，实施前要验证。

---

## 0. 病根：三个失效的制度

1. **行数预算度量大小，不验证结构。** 400 行是"一个变化理由"的粗糙代理；
   代理可被 gaming（压缩、挪窝、拆成互相 import 的两半），内聚本身无人核验。
2. **文档规则没有代码牙齿。** code-structure.md §三写明"达到预算 80% 时，
   下一次改动必须先拆再加功能"——纯文案，门禁不查；同日 §五的"重构提交
   必须行为不变、单独提交"也无机械核验。
3. **门禁本身失效过，且可被绕过。** 2026-11-05 `read_lines` 空转，"干净"
     没有任何意义；R4/R5 期间超预算未登记，门禁红数日，**发布改走人工同步
     流程绕开 deploy.ps1 预检**——制度被绕而非执行，且无代价。

## 1. 设计原则

- **核验规则，不核验大小。** 行数只配做"触发拆分"的阈值；真正要判的是可从
  代码结构直接读出的事实：依赖方向、无环、锁纪律、契约形态。
- **每条规则三要素**：机械可判（无主观）、失败信息可操作（文件+方向+修法）、
  跑在既有门禁链上（`check_structure.py` → deploy 预检），且**绕过的代价
  高于遵守**（红 = 不允许发布，没有"人工同步"这条路）。
- **门禁也要被门禁。** 每条新检查配"故意违反"的最小 fixture 测试
  （tests/test_structure_gates.py）——门禁自己坏时报的"干净"没有意义，
  这个教训 2026-11-05 已经付过学费。

## 2. 规则集（按可判性分级，误报率从低到高）

### A. 依赖图规则（耦合；AST 可判，零主观）——直接 error

| # | 规则 | 判据 | 当日实证 |
|---|---|---|---|
| A1 | **无环** | modules/、agent_node/、tools/ 的 import 图不允许环（DFS/Tarjan） | 现有门禁只查登记过的横向 import **对**，环从来没查过（未核实是否存在存量环，实施先跑一遍基线） |
| A2 | **分层方向** | 声明层表（api → runner → store → kernel），import 只能向下；modules/ 的 `*_api/_runner/_store` 命名已是事实分层，代码化成显式表 | node 拆分时 front_http → node_front/worker_pool → worker_main/acp_session 的方向是口头约定，无核验 |
| A3 | **扇出上限** | 单模块 import 的项目内模块 > N（建议 6）→ warning，编排面显式登记 | tasks_api/agent_nodes 这类编排面需要登记理由 |

### B. 变化理由规则（内聚代理；阈值+登记）——warning 起步

| # | 规则 | 判据 |
|---|---|---|
| B1 | **80% 增长闸** | 相对 main 的 diff 给一个已 >80% 预算（320/400）的文件**新增行** → error："先拆再加"。直接杀死"压文档字符串蹭预算"——压不出新增空间，必须真拆 |
| B2 | **公开面大小** | 模块公开（非下划线）顶层定义 > N → warning（god module 代理） |
| B3 | **churn 耦合** | 近 30 提交共同出现 ≥5 次的文件对 → warning："事实上同一变化理由，考虑合并或声明边界"——给"拆完又长回去"早期信号 |

### C. 契约与纪律规则（当日三个 bug 的直接规则）——直接 error

| # | 规则 | 判据 | 当日实证 |
|---|---|---|---|
| C1 | **锁纪律** | `with self._lock:` 块内不得调用"自己拿同一把锁"的方法（锁→方法表白名单：_lock → {_save}） | node_front 的 create/markDead 持锁调 `_save()`，`_save` 再拿同一把非重入锁 → **生产热路径死锁** |
| C2 | **持久化不许静默失败** | `_save`/原子写类函数的 `except OSError: pass` → 至少要 log；data 目录不存在属调用方契约违反（另立规：store 类 __init__ 必须 makedirs） | data 目录缺失时 sessions.json 静默不落盘，测试第二条断言才暴露 |
| C3 | **HTTP 处理器必须发出响应** | `do_GET/do_POST/...` 的 `return` 只允许 `self._json(...)` / `self._proxyStream(...)` / 404 兜底；禁止 `return self._proxy(...)` 这类把 (status, payload) 元组原样返回的形态 | front_http.do_GET 的 `/meta` 与 `/events` 两路元组未解包 → 连接被关、无响应（RemoteDisconnected） |
| C4 | **路由覆盖** | 对比 handler 路由表与测试里出现过的路径集合，未覆盖路由 → warning | `/api/sessions/<sid>`（GET meta）从未被测试打过，C3 的 bug 因此活过整轮单测 |
| C5 | **桩-门面一致性** | 测试里替身对象的公开方法集 ⊇ 真实门面的公开方法集（可用 `dir()` 差集断言） | 拆分后 `workerRequest/readPort/workerAlive` 搬进 pool，front_http 调不到——单测全绿（桩还模仿旧接口），scratch 真链路才红。已在 `test_node_front_http.py` 落地为断言 |
| C6 | **启动贴回（adopt）** | 持久化条目载入即 husk 的实现，必须配一个"活 worker 复活"的路径与测试 | `_entry()` 工厂把所有条目无条件标 archived，设计稿 §4 的"ping 通即贴回"整段缺失——单测全绿，真链路（杀 front 重启后续聊）才红 |

## 3. 落地方式

1. **新工具 `tools/check_coupling.py`**：A1–A3（import 图）+ C1–C3（AST 形态扫描）。
   `check_structure.py` 增加 B1（diff 感知，接受 `--base main`）。
2. **接门禁链**：deploy.ps1 预检已调 check_structure；把 check_coupling 并进
   同一预检步。**ops.md 同步写明：门禁红只有"修代码/修门禁"两条路，
   不存在第三条**——R4/R5 的绕门禁发布写进"已否决的设计"。
3. **门禁自检**：`tests/test_structure_gates.py`，每条规则一个故意违反的
   最小 fixture（临时目录造环 import、持锁调 save、return 元组的 do_GET），
   断言工具报出对应规则——门禁坏则这些测试红。
4. **灰度**：B 系与 A3/C4 先 warning 两个迭代再升 error；A1/A2/C1–C3 零误报
   （形态判定），直接 error。
5. **例外表加"到期"列**（code-structure.md §七）：到期未收敛自动升级 error。

## 4. 成本与边界（诚实声明）

- AST 形态扫描有漏判（动态 import、getattr 转发）——本规则集只覆盖静态
  可判的形态，不追求完备；漏判是 warning 级理由，不是 error 级理由。
- B3 churn 耦合依赖 git 历史，CI 无 .git 时降级跳过（打印跳过，不算失败）。
- 分层表（A2）是一次性录入成本，之后每次新增模块都要声明层——这是
  **有意的摩擦**：逼实施者回答"这个模块因什么而变"。
- 本套门禁管"别烂"，不管"变好"：内聚的最终裁判仍是 review 与验收方
  （COLLABORATION §5），门禁负责把"可机械判的那部分"变成红线。

## 5. 与现有文档的关系

- `code-structure.md`：§三 80% 规则搬进门禁（B1）；§五拆分纪律增加
  "持锁不调锁方法"（C1）与"do_* 只准发响应"（C3）；§七例外表加到期列。
- `ops.md`：门禁红的处置路径唯一化（无人工同步旁路）。
- 本稿落地后正文并入 code-structure.md，plan/ 惯例留存。
