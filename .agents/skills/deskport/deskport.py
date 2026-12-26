"""Deskport Agent API 的极简 Python 封装（仅依赖标准库）。

CLI 正本是仓库 sdk/deskport_cli.py（`deskport` 命令: login/profile/
federation/task-*/sftp-*/exec --timeout/task-watch）。本文件是技能包
单文件客户端: driver.py/wi.py 以库方式 import 它, 技能包也只发这一个
文件——故保留为冻结的离线退路, 不再新增子命令; 新 CLI 功能只加 sdk。

    import deskport
    h = deskport.connect()          # 读 .deskport.json 的 url/node/insecure/cafile
    print(h.sh("uptime"))           # 返回 stdout，失败抛 CommandError
    repo = h.cd("E:/data")          # 绑定工作目录（路径按目标机器 OS：Windows E:/data，Linux /srv/app）；相对路径都按它解析
    print(repo.sh("git log --oneline -5"))
    print(repo.ls("."))
    repo.write("notes.txt", "hello"); print(repo.read_text("notes.txt"))

配置（后者覆盖前者）：脚本同目录 .deskport.json → 环境变量 DESKPORT_URL / DESKPORT_NODE /
DESKPORT_INSECURE=1 → 函数参数。令牌：参数 token → 环境变量 DESKPORT_TOKEN → 同目录 .agent-token。
证书校验失败 / 握手失败抛 TlsError（文案带三种处理），绝不自动放宽校验。服务端已知行为：exec
输出超过 2 MiB 会被截断、超时上限 600s（truncated=True，sh() 会告警）；命令含 NUL 字符
服务端会 500，这里在客户端提前拒绝。
"""
from __future__ import annotations

import base64
import hashlib
import sys
import http.client
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
import posixpath
import re
import warnings
from dataclasses import dataclass
from pathlib import Path

_HERE = Path(__file__).resolve().parent
# `python -I deskport.py wi …`（隔离模式）不带脚本目录进 sys.path，import wi
# 会 ModuleNotFoundError（反馈 4cf95a35）——这里显式补上，-I 也用得起来
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

# 脚本自带版本：服务端装配技能包时把占位符盖成「构建号 + 内容哈希」——版本跟着脚本走，
# 用户零手动（2026-11-14 用户提议的修正：不依赖任何人"遵守"配置，旧脚本
# 自然带着旧版本，hub 比对后标记 stale 并提醒重拉）。见 app.skillVersionHeaders。
SKILL_VERSION = '__SKILL_VERSION__'

class DeskportError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message

class CommandError(Exception):
    def __init__(self, result: "ExecResult"):
        super().__init__(
            f"command failed (exit={result.exit}, timedOut={result.timed_out}): "
            f"{result.command}\n{result.err.strip() or result.out.strip()}"
        )
        self.result = result

class TlsError(OSError):
    """对端证书/TLS 问题：文案带下一步怎么修；绝不自动放宽校验。"""

def _tlsHint(reason) -> str:
    """证书校验失败 / 握手失败的一句人话 + 三种处理；文案要区分「不受信任」与「连不上」。"""
    head = ('对端证书校验失败（自签证书：常见于反向代理 / frp 隧道的 HTTPS 入口）'
            if isinstance(reason, ssl.SSLCertVerificationError) else
            f'对端 TLS 握手失败（{(reason.args or (reason,))[-1]}）——不是证书不受信任，先核地址/端口与隧道是否在线')
    return (head + '\n  三种处理，按可信度从高到低：\n'
            '   1) 把对端证书存成文件，用 connect(cafile="/path/to/cert.pem") 或 .deskport.json 的 "cafile" 键\n'
            '   2) 确认对端就是你要连的那台 Deskport 时，在 .deskport.json 加 "insecure": true\n'
            '   3) 同一网段可改用内网明文地址（http://<host>:6789，不需要证书）\n'
            '  注意：只有在你确认连的是自己的 Deskport 时才可用 2) 或 3)。')

@dataclass
class ExecResult:
    command: str
    exit: int | None
    out: str
    err: str
    timed_out: bool
    truncated: bool
    duration_ms: int

    @property
    def ok(self) -> bool:
        return self.exit == 0 and not self.timed_out

    def check(self) -> "ExecResult":
        if not self.ok:
            raise CommandError(self)
        return self

    def __str__(self) -> str:
        return self.out

@dataclass
class Entry:
    name: str
    path: str
    size: int
    mtime: int
    dir: bool

    def __repr__(self) -> str:
        return f"{self.name}{'/' if self.dir else ''}"

class Deskport:
    def __init__(self, base_url: str | None = None, token: str | None = None,
                 token_file: str | os.PathLike | None = None, insecure: bool = False,
                 cafile: str | None = None, http_timeout: float = 60, pin: bool = False):
        self.base_url = (base_url or os.environ.get("DESKPORT_URL", "")).rstrip("/")
        if not self.base_url:
            raise ValueError('需要 base_url：.deskport.json 的 "url" 键、环境变量 DESKPORT_URL 或参数 url')
        self._token = token or os.environ.get("DESKPORT_TOKEN") or self._read_token(token_file)
        if insecure:
            self._ctx = ssl._create_unverified_context()
        else:
            self._ctx = ssl.create_default_context(cafile=cafile)
            if pin and cafile:
                # 证书锁定：只信任 cafile 里这一张自签名证书，不再校验主机名（同一张证书服务 dx/yd/lt 多个运营商入口，SAN 只有 dx）
                self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                self._ctx.check_hostname, self._ctx.verify_mode = False, ssl.CERT_REQUIRED
                self._ctx.load_verify_locations(cafile=cafile)
        self.http_timeout = http_timeout
        self.skillVersion, self.lastHeaders, self._staleWarned = SKILL_VERSION, {}, False

    @property
    def skillStale(self) -> dict | None:
        """技能包过期：hub 在响应头里打了 X-Deskport-Skill-Stale 标记；None=最新。"""
        if self.lastHeaders.get('x-deskport-skill-stale') != '1':
            return None
        return {'local': self.skillVersion, 'current': self.lastHeaders.get('x-deskport-skill-version', '')}

    @staticmethod
    def _read_token(token_file) -> str:
        p = Path(token_file) if token_file else _HERE / ".agent-token"
        try:
            return p.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            raise ValueError(f"找不到令牌：写进同目录的 .agent-token（当前找 {p}）或设环境变量 DESKPORT_TOKEN") from None

    def __repr__(self) -> str:  # 不泄露令牌
        return f"Deskport({self.base_url!r})"

    # ---- 底层请求 ----
    def _warnStaleSkill(self):
        """本地技能包落后线上时提醒一次（2026-11-14 提议：旧脚本要能收到「请更新」）。"""
        stale = self.skillStale
        if not stale or self._staleWarned:
            return
        self._staleWarned = True
        import sys
        print("deskport: 技能包过期（本地 %s → 线上 %s）——重拉：curl -s -k %s/api/agent/skill.zip "
              "-o deskport-skill.zip && unzip -oq deskport-skill.zip -d ./deskport-skill/"
              % (stale['local'], stale['current'], self.base_url), file=sys.stderr)

    def _request(self, method: str, path: str, body: dict | None = None,
                 timeout: float | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("X-Agent-Token", self._token)
        if self.skillVersion:
            req.add_header("X-Deskport-Skill-Version", self.skillVersion)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            for attempt in (1, 2):   # 隧道偶尔截断大响应（IncompleteRead）；GET 幂等，重试一次
                try:
                    with urllib.request.urlopen(req, context=self._ctx,
                                                timeout=timeout or self.http_timeout) as r:
                        self.lastHeaders = {k.lower(): v for k, v in r.headers.items()}
                        self._warnStaleSkill()
                        return json.loads(r.read().decode("utf-8"))
                except http.client.IncompleteRead:
                    if method != "GET" or attempt == 2:
                        raise
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                j = json.loads(raw)
                msg = j.get("error", raw)
                hints = {k: v for k, v in j.items() if k not in ("error", "code")}
            except ValueError:
                msg, hints = raw.strip()[:300], {}
            if hints:   # availableHosts / nodes / models / shells / requestId 等提示
                msg += " " + json.dumps(hints, ensure_ascii=False)[:500]
            raise DeskportError(e.code, msg) from None
        except (urllib.error.URLError, ssl.SSLError) as e:
            r = getattr(e, "reason", e)   # urllib 把握手层的 OSError 包成 URLError，reason 才是原始异常
            if isinstance(r, ssl.SSLError):
                raise TlsError(_tlsHint(r)) from None
            raise

    # ---- 持久会话 / 任务派活 ----
    def session(self, host: str, cwd: str | None = None) -> "Session":
        body = {"node": host, "cwd": cwd} if cwd else {"node": host}
        return Session(self, self._request("POST", "/api/agent/ssh/sessions", body)["sessionId"])

    def nodes(self) -> list[dict]:
        return self._request("GET", "/api/tasks/nodes")["nodes"]

    # ---- 工作线（R5-1a）：接力棒由 Deskport 保存，新任务自动注入，执行方轮末回写 WORKLINE.md ----
    def worklines(self) -> list[dict]:
        return self._request("GET", "/api/worklines").get("worklines", [])

    def workline(self, wid: str) -> "Workline":
        return Workline(self, wid)

    def create_workline(self, wid: str, title: str, doc: str, policy: dict | None = None,
                        mode: str = "default", repo: str = "", branch: str = "") -> "Workline":
        """doc = 接力棒初稿（markdown）；policy 会带到这条工作线上开的每个任务。"""
        self._request("POST", "/api/worklines", {
            "id": wid, "title": title, "doc": doc, "policy": policy or {},
            "defaults": {"mode": mode}, "repo": repo, "branch": branch})
        return Workline(self, wid)

    def kimi_sessions(self, cwd: str | None = None) -> list[dict]:
        """Deskport 本机已有的 Kimi CLI 会话（接手候选，最近更新在前）。"""
        q = "?cwd=" + urllib.parse.quote(cwd) if cwd else ""
        return self._request("GET", "/api/tasks/kimi-sessions" + q)["sessions"]

    def tasks(self) -> list[dict]:
        return self._request("GET", "/api/tasks")["tasks"]

    def task(self, task_id: str) -> "Task":
        return Task(self, task_id)

    def create_task(self, prompt: str, node: str = "local", mode: str = "default",
                    cwd: str | None = None, paths: list[str] | None = None,
                    model: str | None = None, effort: str | None = None,
                    attachments: dict[str, bytes | str] | None = None,
                    kimi_session: str | None = None, fork: bool = True,
                    policy: dict | None = None, title: str | None = None,
                    expects: str | None = None) -> "Task":
        """派活给 Deskport 托管的智能体。mode=default 逐项审批，全自动显式传 "auto"。
        node=执行点（缺省 "local"）；cwd=执行目录。kimi_session 接手（R4-7）：默认 fork
        副本，fork=False 直接接管原会话（被占用时 409）。model 可选（见 nodes() 的 models）；
        attachments={文件名: 内容} 随任务上传，prompt 上限 4000 字符。policy=审批边界（R4-2）：
        {"allowPaths":[...], "allowCommands":[正则], "denyCommands":[正则], "default":"ask|allow|deny",
        "timeoutSec":n}；边界内自动放行，越界才挂起。title=任务标题（批次 T，≤40 字；
        留空按提示词自动生成，主管派活必须显式给）。expects（批次 G1）=impl/verify 时执行方
        必须调 submit_result 交结构化结果（会话内 MCP 工具，或 result 子命令退路）。"""
        if len(prompt) > 4000:
            raise ValueError(f"prompt {len(prompt)} 字符超过服务端上限 4000；长内容请用 attachments")
        body: dict = {"prompt": prompt, "node": node, "mode": mode}
        if model:
            body["model"] = model
        if effort:
            body["effort"] = effort
        if kimi_session:
            body["kimiSessionId"] = kimi_session
            if not fork:
                body["fork"] = False
        if attachments:
            body["attachments"] = [{"name": n, "contentB64": base64.b64encode(
                d.encode() if isinstance(d, str) else d).decode()} for n, d in attachments.items()]
        if node and node != "local" and not cwd:
            raise ValueError("非本机执行点需要 cwd（该机器上已存在的目录）")
        if cwd:
            body["cwd"] = cwd
        if paths:
            body["paths"] = paths
        if policy:
            body["policy"] = policy
        if title:
            body["title"] = title
        if expects:
            body["expects"] = expects
        return Task(self, self._request("POST", "/api/tasks", body)["task"]["id"])

    # ---- 主管通信（指挥链）：令牌绑了主管才有 ----
    def lead(self) -> dict | None:
        """我绑定的主管（GET /api/agent/lead）；没绑返回 None。"""
        return self._request("GET", "/api/agent/lead").get("lead")

    def inbox(self, after: int = 0, wait: int | None = None) -> tuple[list[dict], int]:
        """收件箱条目（GET /api/agent/leads/inbox）：返回 (entries, lastSeq)。
        after=上次的 lastSeq（只取更新的）；wait=长轮询秒（1–600，语义同任务 wait）。没绑主管 → DeskportError(400)。
        """
        q = "?after=%d" % int(after or 0)
        if wait:
            q += "&wait=%d" % int(wait)
        j = self._request("GET", "/api/agent/leads/inbox" + q)
        return j.get("entries") or [], int(j.get("lastSeq") or 0)

    def report(self, text: str) -> int:
        """向用户汇报（POST /api/agent/leads/report）：一句结论；返回 seq。"""
        return int(self._request("POST", "/api/agent/leads/report",
                                 {"text": text}).get("seq") or 0)

    def inboxAck(self, seq: int) -> dict:
        """确认收件箱读到哪（POST /api/agent/leads/inbox/ack）：readSeq 只增不减。"""
        return self._request("POST", "/api/agent/leads/inbox/ack",
                             {"seq": int(seq)})

    # ---- 平级协调（批次 PM）：任意有效智能体令牌可用 ----
    def registry(self) -> list[dict]:
        """平级登记薄（GET /api/agent/registry）：已注册智能体 + 所在执行点。"""
        return self._request("GET", "/api/agent/registry").get("leads") or []

    def peerMessage(self, to: str, text: str,
                    context: dict | None = None) -> dict:
        """平级消息（POST /api/agent/message）：按 lead id/名寻址，落对方收件箱。"""
        body = {"to": to, "text": text}
        if context is not None:
            body["context"] = context
        return self._request("POST", "/api/agent/message", body)

    def closeTask(self, task_id: str) -> dict:
        """按 id 关闭一个任务（POST /api/tasks/<id>/close）：明确结束会话，
        node 侧进程立即回收；悬着的任务占名额，干完了就关（协作原则 §6）。"""
        return self._request("POST", f"/api/tasks/{task_id}/close", {})

    def submit_result(self, task_id: str, data: dict) -> dict:
        """提交结构化结果（批次 G1，POST /api/tasks/<id>/result）：会话内 MCP 工具
        submit_result 之外的退路；校验失败 400 带逐字段 errors，可改后重交。"""
        return self._request("POST", f"/api/tasks/{task_id}/result", data)

    def approve(self, task_id: str, request_id: str, deny: bool = False,
                option_id: str = "") -> dict:
        """审批挂起的请求（主管处理下属 escalation 的一行式）：deny=True 拒绝；
        否则自取 allow_once 选项，取不到就报错（不静默授予会话级授权）。"""
        if not deny and not option_id:
            ev = self._request("GET", f"/api/tasks/{task_id}/events"
                              "?types=permission_request").get("events") or []
            for e in ev:
                if str(e.get("requestId") or "") == str(request_id):
                    for opt in e.get("options") or []:
                        if opt.get("kind") == "allow_once":
                            option_id = opt.get("optionId") or ""
                            break
                    break
            if not option_id:
                raise ValueError(f"请求 {request_id} 没有 allow_once 选项（不授予会话级授权）——请 report 上交用户")
        return self._request("POST", f"/api/tasks/{task_id}/permission",
                             {"requestId": request_id, "optionId": option_id,
                              "deny": bool(deny)})

    # ---- 端点 ----
    def hosts(self) -> list[dict]:
        return self._request("GET", "/api/agent/hosts")["hosts"]

    def host(self, name: str, cwd: str | None = None) -> "Host":
        return Host(self, name, cwd)

    # ---- 主管（批次 SR：全权令牌自助成为外部主管，无需用户操作）----
    def register_lead(self, name: str, project: str = "") -> dict:
        """用本令牌自助成为外部主管（仅全权令牌可用）。服务端建 kind=external
        主管并把调用令牌绑上去；已绑同名 → 200，冲突 → 409；受限/联邦/设备令牌 403。"""
        body = {"name": name}
        if project:
            body["project"] = project
        return self._request("POST", "/api/agent/lead", body)["lead"]

    def upload(self, name: str, data: bytes | str) -> str:
        """上传文件到 Deskport 本机任务区，返回本机路径（可放进 create_task 的 paths）。"""
        if isinstance(data, str):
            data = data.encode("utf-8")
        j = self._request("POST", "/api/tasks/files",
                          {"name": name, "contentB64": base64.b64encode(data).decode()})
        return j.get("path") or j

    def run(self, host: str, command: str, timeout: int = 30, check: bool = False,
            cwd: str | None = None, shell: str | None = None) -> ExecResult:
        """shell 仅对 node="local" 有效：bash（默认）/ powershell / pwsh。"""
        if "\x00" in command:
            raise ValueError("命令里含 NUL 字符（服务端会 400）")
        timeout = max(1, min(600, int(timeout)))
        body = {"node": host, "command": command, "timeoutSec": timeout}
        if cwd:
            body["cwd"] = cwd          # heredoc+cwd 的服务端 bug 已于 2026-11-10 修复
        if shell:
            body["shell"] = shell
        j = self._request("POST", "/api/agent/ssh/exec", body, timeout=timeout + 30)
        res = ExecResult(command=command, exit=j.get("exit"), out=j.get("out", ""),
                         err=j.get("err", ""), timed_out=bool(j.get("timedOut")),
                         truncated=bool(j.get("outTruncated")), duration_ms=j.get("durationMs", 0))
        return res.check() if check else res

    def ls(self, host: str, path: str) -> list[Entry]:
        j = self._request("POST", "/api/agent/sftp/list", {"node": host, "path": path})
        ents = [Entry(e["name"], e.get("path", path.rstrip("/") + "/" + e["name"]),
                      e.get("size", 0), e.get("mtime", 0), bool(e.get("dir")))
                for e in j["entries"]]
        return sorted(ents, key=lambda e: (not e.dir, e.name))

    CHUNK = 4 * 1024 * 1024

    def read(self, host: str, path: str, offset: int | None = None, length: int | None = None) -> bytes:
        """整读；超过 8MB（413）时自动按 offset/length 分块拼接。"""
        if offset is not None or length is not None:
            body = {"node": host, "path": path, "offset": offset or 0}
            if length is not None:
                body["length"] = length
            return base64.b64decode(self._request("POST", "/api/agent/sftp/get", body)["contentB64"])
        try:
            j = self._request("POST", "/api/agent/sftp/get", {"node": host, "path": path})
            return base64.b64decode(j["contentB64"])
        except DeskportError as e:
            if e.status != 413:
                raise
        parts, off = [], 0
        while True:
            j = self._request("POST", "/api/agent/sftp/get",
                              {"node": host, "path": path, "offset": off, "length": self.CHUNK})
            b = base64.b64decode(j["contentB64"])
            parts.append(b)
            off += len(b)
            if not b or off >= j.get("total", off):
                return b"".join(parts)

    def write(self, host: str, path: str, data: bytes | str) -> dict:
        if isinstance(data, str):
            data = data.encode("utf-8")
        return self._request("POST", "/api/agent/sftp/put",
                             {"node": host, "path": path,
                              "contentB64": base64.b64encode(data).decode(),
                              "sha256": hashlib.sha256(data).hexdigest()})

class Session:
    """持久 SSH 会话：cd / export / source 在多条命令间延续。用 with 自动关闭。"""

    def __init__(self, dp: Deskport, sid: str):
        self.dp, self.id = dp, sid

    def run(self, command: str, timeout: int = 30, combined: bool = False, full: bool = False) -> dict:
        """超时 timedOut=True、exit=None；上一条没跑完回 409 busy；exit 后 alive=False、之后 410。本机只支持 bash。"""
        body = {"command": command, "timeoutSec": max(1, min(600, int(timeout)))}
        if combined:
            body["combined"] = True
        if full:
            body["full"] = True
        return self.dp._request("POST", f"/api/agent/ssh/sessions/{self.id}", body,
                                timeout=timeout + 30)

    def sh(self, command: str, **kw) -> str:
        j = self.run(command, **kw)
        if j.get("exit") != 0:
            raise RuntimeError(f"exit={j.get('exit')}: {command}\n{j.get('err') or j.get('out')}")
        return j.get("out", "")

    def close(self) -> None:
        try:
            self.dp._request("DELETE", f"/api/agent/ssh/sessions/{self.id}")
        except DeskportError as e:
            if e.status != 404:
                raise

    def __enter__(self): return self

    def __exit__(self, *exc): self.close()


class Task:
    """派出去的智能体任务。events() 增量拉事件，wait() 轮询到本轮结束。"""

    DONE = ("waiting", "failed", "closed", "cancelled")

    def __init__(self, dp: Deskport, tid: str):
        self.dp, self.id, self.seq = dp, tid, 0
        self.pending_tools: list[dict] = []   # 最近的工具调用，审批时用来看它要做什么

    def __repr__(self) -> str:
        return f"Task({self.id!r})"

    def info(self, events: bool = False) -> dict:
        """任务详情。服务端会把全部事件塞进详情（很长），默认剥掉；要事件用 events()。"""
        j = self.dp._request("GET", f"/api/tasks/{self.id}" + ("?events=1" if events else ""))
        j = j.get("task", j)
        if not events:
            j.pop("events", None)   # 旧版服务端默认内嵌事件，客户端剥掉
        return j

    def until(self, timeout: int = 600) -> dict | None:
        """服务端阻塞等待（R4-3）：等到本轮结束 / 需人工审批 / 超时，返回精简结果
        {status, finalText, pending, stats, lastSeq, error} 并推进 self.seq；旧版 404 返 None。"""
        try:
            j = self.dp._request("GET", f"/api/tasks/{self.id}/wait?after={self.seq}&timeout={int(timeout)}",
                                 timeout=int(timeout) + 30)
        except DeskportError as e:
            if e.status == 404:
                return None
            raise
        self.seq = j.get("lastSeq", self.seq)
        return j

    def events(self) -> list[dict]:
        # 实测参数名是 after（手册写的 since 会被忽略、每次返回全量）；再按 seq 去重兜底
        j = self.dp._request("GET", f"/api/tasks/{self.id}/events?after={self.seq}")
        evs = [e for e in j.get("events", []) if e.get("seq", 0) > self.seq]
        if evs:
            self.seq = max(e.get("seq", 0) for e in evs)
        return evs

    def wait(self, poll: float = 2.5, timeout: float = 1800, on_event=None, on_permission=None) -> dict:
        """轮询到 waiting/failed/closed；遇 permission_request：有 on_permission 就按其返回 (optionId, deny) 审批，否则返回给调用方。"""
        import time
        end = time.time() + timeout
        while time.time() < end:
            for e in self.events():
                if on_event:
                    on_event(e)
                if e.get("type") == "tool":
                    self.pending_tools.append(e)
                if e.get("type") == "permission_request":
                    if not on_permission:
                        return {"status": "permission_request", "event": e}
                    opt, deny = on_permission(e)
                    self.permission(e.get("requestId") or e.get("id"), opt, deny)
                    self.pending_tools.clear()
            info = self.info()
            if info.get("status") in self.DONE:
                return info
            time.sleep(poll)
        raise TimeoutError(f"task {self.id} 超过 {timeout}s 未结束")

    def compact(self) -> dict:
        """压缩执行方会话上下文（Kimi 的 /compact，后台进行，完成后生效）；一批活结束时用。"""
        return self.message("/compact")

    def message(self, text: str) -> dict:
        return self.dp._request("POST", f"/api/tasks/{self.id}/message", {"text": text})

    def permission(self, request_id: str, option_id: str, deny: bool = False) -> dict:
        return self.dp._request("POST", f"/api/tasks/{self.id}/permission",
                                {"requestId": request_id, "optionId": option_id, "deny": deny})

    def answer(self, request_id: str, text: str) -> dict:
        """答复下属的提问（批次 L L2）：审批按"允许"放行，答复立即投递。"""
        return self.dp._request("POST", f"/api/tasks/{self.id}/answer",
                                {"requestId": request_id, "text": text})

    def cancel(self) -> dict:
        return self.dp._request("POST", f"/api/tasks/{self.id}/cancel", {})

    def close(self) -> dict:
        return self.dp._request("POST", f"/api/tasks/{self.id}/close", {})


class Workline:
    """工作线：主控只对工作线说话，Deskport 决定投递到当前任务 / 排队 / 开新任务。"""

    def __init__(self, dp: Deskport, wid: str):
        self.dp, self.id = dp, wid

    def __repr__(self) -> str:
        return f"Workline({self.id!r})"

    def info(self) -> dict:
        """{workline:{id,title,doc,rev,currentTask,context,nextAction,...}}"""
        j = self.dp._request("GET", f"/api/worklines/{self.id}")
        return j.get("workline", j)

    def send(self, text: str, **task_opts) -> tuple[str, "Task"]:
        """发一句话：返回 (routed, Task)。routed ∈ new/message/queued。task_opts 用于新开任务时（node、cwd、mode、model…）。"""
        j = self.dp._request("POST", f"/api/worklines/{self.id}/tasks",
                             {"prompt": text, **task_opts}, timeout=150)
        return j.get("routed", ""), Task(self.dp, (j.get("task") or {}).get("id") or j.get("taskId"))

    def update_doc(self, doc: str, base_rev: str) -> dict:
        """主控改接力棒；base_rev 不匹配（执行方刚回写过）返回 409。"""
        return self.dp._request("PUT", f"/api/worklines/{self.id}", {"doc": doc, "baseRev": base_rev})

    def rotate(self, text: str, **task_opts) -> "Task":
        """上下文太大时换新会话：新任务自动带最新接力棒，旧任务 close。"""
        j = self.dp._request("POST", f"/api/worklines/{self.id}/rotate", {"prompt": text, **task_opts}, timeout=150)
        return Task(self.dp, (j.get("task") or {}).get("id") or j.get("taskId"))

    def delete(self) -> dict:
        return self.dp._request("DELETE", f"/api/worklines/{self.id}")


class Host:
    """绑定到某台主机（可选绑定工作目录）的快捷对象。"""

    def __init__(self, dp: Deskport, name: str, cwd: str | None = None, shell: str | None = None):
        self.dp, self.name, self.cwd, self.shell = dp, name, cwd, shell

    def __repr__(self) -> str:
        return f"Host({self.name!r}" + (f", cwd={self.cwd!r})" if self.cwd else ")")

    def cd(self, path: str) -> "Host":
        """返回绑定了工作目录的新 Host（相对路径基于当前 cwd）。"""
        return Host(self.dp, self.name, self.path(path), self.shell)

    def using(self, shell: str | None) -> "Host":
        """返回改用指定 shell 的新 Host（仅 local：bash/powershell/pwsh）。"""
        return Host(self.dp, self.name, self.cwd, shell)

    def path(self, p: str) -> str:
        p = p.replace("\\", "/") if p else p   # Windows 路径统一成正斜杠
        if (p and re.match(r"^[A-Za-z]:/", p)) or posixpath.isabs(p) or not self.cwd:
            return posixpath.normpath(p) if p else p
        return posixpath.normpath(posixpath.join(self.cwd, p))

    def run(self, command: str, timeout: int = 30, check: bool = False, cwd: str | None = None) -> ExecResult:
        cwd = self.path(cwd) if cwd else self.cwd
        return self.dp.run(self.name, command, timeout=timeout, check=check, cwd=cwd,
                           shell=self.shell)

    def session(self, cwd: str | None = None) -> Session:
        """持久会话，默认从当前绑定目录开始。"""
        return self.dp.session(self.name, self.path(cwd) if cwd else self.cwd)

    def sh(self, command: str, **kw) -> str:
        """执行并返回 stdout；失败抛 CommandError，输出被截断时告警。"""
        r = self.run(command, check=True, **kw)
        if r.truncated:
            warnings.warn(f"输出超过服务端上限（2 MiB）被截断：{command[:80]}", stacklevel=2)
        return r.out

    def ls(self, path: str = ".") -> list[Entry]:
        return self.dp.ls(self.name, self.path(path))

    def read(self, path: str, offset: int | None = None, length: int | None = None) -> bytes:
        return self.dp.read(self.name, self.path(path), offset, length)

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        return self.read(path).decode(encoding, "replace")

    def write(self, path: str, data: bytes | str) -> dict:
        return self.dp.write(self.name, self.path(path), data)


def _stdinUtf8():
    """stdin 按字节读后显式 UTF-8 解码（与 wi.py 同款，反馈 4cf95a35）：
    Windows 的 sys.stdin.read() 走 cp936+surrogateescape，UTF-8 字节会变成
    孤立代理字符流去服务端炸 500。"""
    try:
        return sys.stdin.buffer.read().decode('utf-8')
    except UnicodeDecodeError as e:
        print("错误：stdin 不是合法 UTF-8（%s）" % e, file=sys.stderr)
        raise SystemExit(2)


def _load_config() -> dict:
    cfg: dict = {}
    f = _HERE / ".deskport.json"
    if f.exists():
        cfg.update(json.loads(f.read_text(encoding="utf-8")))
    for key in ("url", "host", "node"):
        if v := os.environ.get(f"DESKPORT_{key.upper()}"):
            cfg[key] = v
    if os.environ.get("DESKPORT_INSECURE"):
        cfg["insecure"] = os.environ["DESKPORT_INSECURE"] not in ("0", "", "false")
    return cfg


def connect(host: str | None = None, url: str | None = None, insecure: bool | None = None,
            cwd: str | None = None, **kw) -> Host:
    """按配置一步拿到 Host。host 参数也接受配置/环境里的旧名 host（node 优先）。"""
    cfg = _load_config()
    url = url or cfg.get("url")
    host = host or cfg.get("node") or cfg.get("host")
    insecure = bool(cfg.get("insecure", False)) if insecure is None else insecure
    if not url:
        raise ValueError('url 为空：.deskport.json 的 "url" 键（缺这个键或留空都算），也可用环境变量 DESKPORT_URL 或 --url')
    if not host:
        raise ValueError('node 为空：.deskport.json 的 "node" 键（缺这个键或留空都算），也可用环境变量 DESKPORT_NODE 或 --node；"host" 是旧名仍接受')
    h = Deskport(url, insecure=insecure, cafile=kw.pop("cafile", cfg.get("cafile")),
                 pin=kw.pop("pin", bool(cfg.get("pin"))), **kw).host(host)
    return h.cd(cwd) if cwd else h


def _waitTask(task, seconds, allow, deny):
    """等到本轮结束并打印最终回复，返回进程退出码。卡审批时不傻等：打印 PENDING +
    怎么放行，以 4 结束（无人值守时唯一能看见"它在等人"的方式）。seconds：None=缺省等 900s，0=建完即退，N=等 N 秒（封顶 900）。"""
    import sys, time
    budget = 900 if seconds is None else max(0, min(int(seconds), 900))
    if not budget: return 0
    end = time.time() + budget
    while time.time() < end:
        try:
            info = task.wait(poll=3, timeout=max(5, end - time.time()))
        except TimeoutError:
            break
        if info.get("status") == "permission_request":
            ev = info.get("event") or {}
            rid = ev.get("requestId") or ev.get("id") or ""
            what = ev.get("name") or ev.get("title") or ev.get("command") or ""
            opts = ev.get("options") or []
            if allow or deny:
                opt = (opts[0] or {}).get("optionId") if opts else None
                task.permission(rid, opt, deny=bool(deny))
                continue
            print("PENDING 任务 %s 在等审批：%s —— %s（放行加 --allow，拒绝加 --deny）"
                  % (task.id, rid, str(what)[:120]), file=sys.stderr)
            return 4
        text = info.get("finalText") or info.get("lastText") or ""
        if text:
            print(text)
        if info.get("status") not in ("running", "queued"):
            return 0 if info.get("status") == "waiting" else 1
    print("TIMEOUT 任务 %s 未在 %ss 内结束（当前状态见 deskport.py tasks）" % (task.id, budget),
          file=sys.stderr)
    return 3


def _unmangle(p):
    """还原 MSYS 把 /mnt 之类路径改写到 Git 安装目录下的改写（wi.py 的 --spec 复用）。"""
    if not p or not (len(p) > 2 and p[1] == ":" and p[2] in "/\\"):
        return p
    import shutil
    roots = {os.environ.get("MSYS_ROOT", "")}
    if bash := shutil.which("bash"):   # ...\Git\usr\bin\bash.exe 或 ...\Git\bin\bash.exe
        b = Path(bash).resolve()
        roots |= {str(b.parents[1]), str(b.parents[2])}
    norm = p.replace("\\", "/")
    for r in sorted(filter(None, roots), key=len, reverse=True):
        r = r.replace("\\", "/").rstrip("/")
        if norm.lower().startswith(r.lower() + "/"):
            return norm[len(r):]
    return p


if __name__ == "__main__":
    import argparse, sys

    for s in (sys.stdout, sys.stderr): getattr(s, "reconfigure", lambda **k: None)(encoding="utf-8")   # Windows 控制台默认 GBK
    if len(sys.argv) > 1 and sys.argv[1] == "wi":   # 工作项子命令在 wi.py（本文件在行数存量上限内）
        import wi
        sys.exit(wi.main(sys.argv[2:]))

    ap = argparse.ArgumentParser(description="Deskport 技能客户端 CLI（冻结退路; 正本 sdk/deskport_cli.py 的 deskport 命令; 默认读 .deskport.json）")
    ap.add_argument("--url")
    ap.add_argument("--node", help="目标机器（local 或 GET /api/agent/hosts 里的名字；旧名 --host 的配置键仍读）")
    ap.add_argument("-k", "--insecure", action="store_true", default=None)
    ap.add_argument("-C", "--cwd", help="远端工作目录")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hosts")
    p = sub.add_parser("lead", help="主管：--register <名字> 自助成为外部主管（全权令牌）；不带则看当前绑定")
    p.add_argument("--register", metavar="名字", help="用本令牌注册成为外部主管")
    p.add_argument("--project", help="主管备注（课题/项目，可空）")
    p = sub.add_parser("run"); p.add_argument("command"); p.add_argument("-t", "--timeout", type=int, default=30)
    p = sub.add_parser("ls"); p.add_argument("path", nargs="?", default=".")
    p = sub.add_parser("cat"); p.add_argument("path")
    p = sub.add_parser("task", help="建任务（把活派给托管的智能体）")
    p.add_argument("prompt")
    p.add_argument("-n", "--node", help="执行点（缺省 local）")
    p.add_argument("-m", "--mode", default="default", help="default=危险操作等审批 / auto=全自动")
    p.add_argument("--model", help="执行点支持的模型名（缺省用执行点默认）")
    p.add_argument("--effort", help="推理强度（off/low/medium/high/max，按模型支持；缺省用模型默认）")
    p.add_argument("--title", help="任务标题（≤40 字，建议 ≤24；派活必须给，留空则按提示词自动生成）")
    p.add_argument("--session", metavar="会话编号", help="接回原 Kimi 会话继续干活（返工/复验复用执行方）：直接接管原会话不用副本，被占用时 409")
    p.add_argument("--fork", action="store_true", help="配合 --session：fork 副本接手（免 60s 占用超时，反馈 77933914）")
    p.add_argument("--expects", choices=["impl", "verify"], default=None,
                   help="要求结构化交付（批次 G1）：impl=实施 / verify=验收；执行方须调 submit_result 提交")
    p.add_argument("--result", action="store_true", help="不建任务：把 positional 当任务 id，打印它的最新结构化结果 JSON")
    p.add_argument("--wait", nargs="?", const=900, type=int, default=None,
                   metavar="秒", help="建完就等它结束并打印最终回复：不传=等 900 秒（封顶 900）；0=建完即退；N=等 N 秒")
    p.add_argument("--no-wait", dest="wait", action="store_const", const=0, help="--wait 0 的别名：建完打印 id 即退，不等执行方")
    p.add_argument("--allow", action="store_true", help="卡在审批时按策略默认放行，继续等")
    p.add_argument("--deny", action="store_true", help="卡在审批时拒绝，继续等")
    p = sub.add_parser("tasks", help="列出任务（id / 状态 / 执行点 / 提示词首行）")
    p = sub.add_parser("inbox", help="收件箱条目（GET /api/agent/leads/inbox），一行一条")
    p.add_argument("--after", type=int, default=0, help="只取 seq 大于它的条目（上次的 lastSeq）")
    p.add_argument("--wait", type=int, default=None, metavar="秒", help="长轮询等新条目（1–600）")
    p = sub.add_parser("report", help="向用户汇报（POST /api/agent/leads/report）")
    p.add_argument("text", help="一句话结论（+ 需要用户决定的事）")
    p = sub.add_parser("registry", help="平级登记薄（GET /api/agent/registry）：谁在线、在哪台执行点")
    p = sub.add_parser("message", help="平级消息（POST /api/agent/message）：发给另一个智能体")
    p.add_argument("--to", required=True, metavar="id|名字", help="收方 lead id 或名字（registry 查）")
    p.add_argument("text", help="消息正文（说清要什么、要多久）")
    p = sub.add_parser("close", help="关闭一个任务（明确结束，回收进程）")
    p.add_argument("tid", help="任务 id")
    p = sub.add_parser("approve", help="审批一个挂起的请求（主管处理下属 escalation）")
    p.add_argument("tid", help="任务 id")
    p.add_argument("request_id", help="requestId（收件箱 escalation 条目里带）")
    p.add_argument("--deny", action="store_true", help="拒绝（缺省批准）")
    p = sub.add_parser("wait", help="等某个任务结束并打印最终回复")
    p.add_argument("tid")
    p.add_argument("--timeout", type=int, default=900, help="等它结束的秒数（封顶 900；0=立即返回）")
    p.add_argument("--allow", action="store_true")
    p.add_argument("--deny", action="store_true")
    p = sub.add_parser("result", help="提交结构化结果（POST /api/tasks/<id>/result）：无 MCP 工具时的退路")
    p.add_argument("--task", required=True, help="任务 id")
    p.add_argument("--json", required=True, metavar="文件", help="结果 JSON 文件（- 读 stdin）")
    p = sub.add_parser("answer", help="答复下属任务的提问（requestId + 答复文本）")
    p.add_argument("tid")
    p.add_argument("requestId")
    p.add_argument("text")
    a = ap.parse_args()

    a.cwd = _unmangle(a.cwd)
    if hasattr(a, "path"):
        a.path = _unmangle(a.path)

    try:
        if a.cmd == "hosts":
            cfg = _load_config()
            dp = Deskport(a.url or cfg.get("url"),
                          insecure=a.insecure if a.insecure is not None else bool(cfg.get("insecure")))
            for h in dp.hosts():
                print(f"{h['name']}\t{h['host']}:{h['port']}\t{h['id']}")
            sys.exit(0)
        if a.cmd in ("lead", "inbox", "report", "close", "approve",
                      "registry", "message"):
            cfg = _load_config()
            dp = Deskport(a.url or cfg.get("url"), insecure=a.insecure if a.insecure is not None else bool(cfg.get("insecure")), cafile=cfg.get("cafile"))
            if a.cmd == "lead":
                if a.register:
                    try:
                        lead = dp.register_lead(a.register, a.project or "")
                    except DeskportError as e:
                        if e.status != 409:
                            raise
                        existing = dp.lead()   # 已绑定的令牌：看现有主管，退出 0
                        if not existing:       # 名字被别的主管占用：真冲突，报错
                            raise
                        lead = existing
                else:
                    lead = dp.lead()
                if not lead:
                    print("（未绑定主管）")
                else:
                    print("\t".join(lead.get(k) or "" for k in ("id", "name", "kind", "status")))
                sys.exit(0)
            if a.cmd == "inbox":
                entries, lastSeq = dp.inbox(a.after, a.wait)
                for e in entries:
                    text = " ".join(str(e.get("text") or "").split())
                    if e.get("resolved"):
                        text += "（已处理）"   # 审批已落定的 escalation：别再当未处理
                    print("%d\t%s\t%s" % (e.get("seq") or 0, e.get("kind") or "",
                                          text))
                print("lastSeq=%d" % lastSeq)
                sys.exit(0)
            if a.cmd == "close":
                print(json.dumps(dp.closeTask(a.tid), ensure_ascii=False))
                sys.exit(0)
            if a.cmd == "approve":
                print(json.dumps(dp.approve(a.tid, a.request_id, deny=a.deny),
                                 ensure_ascii=False))
                sys.exit(0)
            if a.cmd == "registry":
                for r in dp.registry():
                    print("%s\t%s\t%s\t%s\t%s" % (
                        r.get("id") or "", r.get("name") or "",
                        r.get("kind") or "", r.get("status") or "",
                        r.get("node") or "-"))
                sys.exit(0)
            if a.cmd == "message":
                out = dp.peerMessage(a.to, a.text)
                print(json.dumps(out, ensure_ascii=False))
                sys.exit(0)
            print("seq=%d" % dp.report(a.text))
            sys.exit(0)
        if a.cmd in ("task", "tasks", "wait", "result", "answer"):
            cfg = _load_config()
            dp = Deskport(a.url or cfg.get("url"),
                          insecure=a.insecure if a.insecure is not None else bool(cfg.get("insecure")),
                          cafile=cfg.get("cafile"))
            if a.cmd == "result":
                raw = (_stdinUtf8() if a.json == "-"
                      else Path(a.json).read_text(encoding="utf-8"))
                data = json.loads(raw)   # 非法 JSON：ValueError，外层统一报错退出 2
                print(json.dumps(dp.submit_result(a.task, data), ensure_ascii=False))
                sys.exit(0)
            if a.cmd == "tasks":
                for t in dp.tasks()[:30]:
                    line = (t.get("title") or t.get("prompt") or "").splitlines() or [""]
                    print("%s  %-9s %-12s %s" % (t.get("id"), t.get("status") or "",
                                                 t.get("node") or "local", line[0][:60]))
                sys.exit(0)
            if a.cmd == "answer":
                r = dp.task(a.tid).answer(a.requestId, a.text)
                print("ANSWERED %s -> %s" % (a.tid, r.get("status") or "已投递"))
                sys.exit(0)
            if a.cmd == "task":
                if a.result:   # 不建任务：打印该 id 的最新结构化结果
                    info = dp.task(a.prompt).info()
                    print(json.dumps(info.get("result") or {}, ensure_ascii=False, indent=1))
                    sys.exit(0)
                # --session：返工/复验接回原会话继续干活（复用执行方）：直接接管不用副本（kimiSessionId + fork=false），被占用时 409
                task = dp.create_task(a.prompt, node=a.node or "local", mode=a.mode,
                                      cwd=_unmangle(a.cwd), model=a.model, effort=a.effort,
                                      title=a.title, kimi_session=a.session,
                                      fork=bool(a.fork) if a.session else True,
                                      expects=a.expects)
                print(task.id)
            else:
                task = dp.task(a.tid)
            sys.exit(_waitTask(task, a.wait if a.cmd == "task" else a.timeout,
                               a.allow, a.deny))
        h = connect(a.node, a.url, a.insecure, a.cwd)
        if a.cmd == "run":
            r = h.run(a.command, timeout=a.timeout)
            sys.stdout.write(r.out); sys.stderr.write(r.err)
            if r.truncated:
                print("\n[deskport] 输出被截断（2 MiB 上限）", file=sys.stderr)
            sys.exit(r.exit if r.exit is not None else 124)
        elif a.cmd == "ls":
            for e in h.ls(a.path):
                print(f"{'d' if e.dir else '-'} {e.size:>10} {e.name}")
        elif a.cmd == "cat":
            sys.stdout.flush(); sys.stdout.buffer.write(h.read(a.path))
    except (DeskportError, ValueError, OSError, http.client.HTTPException) as e:
        print(f"deskport: {e}", file=sys.stderr); sys.exit(2)
