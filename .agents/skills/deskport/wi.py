# -*- coding: utf-8 -*-
"""工作项（批次 G2 流水线）CLI：wi new / ls / show / decide。

主管派**开发类**工作必须走工作项（平台强制：建 worktree、派实施、派验收、
返工回同一会话、集成门禁全自动）；直接建任务只用于调查类。入口在
deskport.py（`python deskport.py wi ...` 转到这里），复用同一个 Deskport
客户端与 .deskport.json 配置。
"""
import argparse
import json
import sys
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from deskport import Deskport, DeskportError, _unmangle  # noqa: E402



def _readStdinUtf8():
    """stdin 按字节读后显式 UTF-8 解码（反馈 4cf95a35）。

    Windows 上 sys.stdin.read() 按本地代码页（cp936）+ surrogateescape 解码，
    UTF-8 字节变成孤立代理字符——能发出去但服务端落库时炸（500）。按字节
    读 + UTF-8 解，坏字节直接在这里报清楚，不给乱码流出去的机会。
    """
    try:
        return sys.stdin.buffer.read().decode('utf-8')
    except UnicodeDecodeError as e:
        print("错误：stdin 不是合法 UTF-8（%s）：请确认规格文件是 UTF-8 编码"
              % e, file=sys.stderr)
        raise SystemExit(2)


def _client(a):
    cfg = {}
    cfgfile = HERE / ".deskport.json"
    if cfgfile.exists():
        try:
            cfg = json.loads(cfgfile.read_text(encoding="utf-8"))
        except ValueError:
            cfg = {}
    return Deskport(a.url or cfg.get("url"),
                    insecure=a.insecure if a.insecure is not None else bool(cfg.get("insecure")),
                    cafile=cfg.get("cafile"))


def _request(dp, method, path, body=None):
    return dp._request(method, path, body)


STAGE_TEXT = {'impl': '实施中', 'verify': '验收中', 'integrate': '集成中',
              'queue': '排队中', 'done': '已集成', 'judge': '待判断',
              'fail': '失败', 'cancelled': '已取消'}


def _row(w):
    verdict = w.get("lastVerdict") or ""
    bits = [STAGE_TEXT.get(w.get("stage"), w.get("stage") or "")]
    bits.append("attempt %d/%d" % (w.get("attempt") or 0, w.get("maxAttempts") or 0))
    if verdict:
        bits.append("verdict=%s" % verdict)
    if w.get("state") == "queued" and w.get("queuedFor"):
        share = "、".join(w.get("queuedShare") or []) or "足迹"
        bits.append("等 %s（共享 %s）" % (w["queuedFor"][:8], share))
    if w.get("state") == "needs_judgment":
        bits.append("待判断：%s" % (w.get("judgmentReason") or "")[:60])
    return "%s  %-28s %s" % (w.get("id"), (w.get("title") or "")[:28],
                             " · ".join(bits))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="deskport.py wi",
                                 description="工作项（实施→验收→返工→集成）")
    ap.add_argument("--url")
    ap.add_argument("-k", "--insecure", action="store_true", default=None)
    sub = ap.add_subparsers(dest="wi_cmd", required=True)

    p = sub.add_parser("new", help="建工作项并派实施（开发类活必须走这里）")
    p.add_argument("--project", required=True, help="项目 id（GET /api/settings/projects）")
    p.add_argument("--spec", metavar="文件", help="规格文件路径（本机项目用；远端项目仓库内的路径服务端会经节点读回）")
    p.add_argument("--spec-text", metavar="文本|-", help="规格全文（- 读 stdin；远端项目/仓库外规格用它）")
    p.add_argument("--impl", required=True, help="实施模型")
    p.add_argument("--verify", required=True, help="验收模型（必须与实施不同）")
    p.add_argument("--impl-effort", help="实施推理强度（off/low/medium/high/max，按模型支持）")
    p.add_argument("--verify-effort", help="验收推理强度（off/low/medium/high/max，按模型支持）")
    p.add_argument("--title", help="标题（API ≤40 字，主管建议 ≤24 字；缺省取规格文件名）")
    p.add_argument("--footprint", nargs="+", required=True, metavar="GLOB",
                   help="预计改动的文件/目录（glob，至少一项；用于防冲突调度）")
    p.add_argument("--force-parallel", action="store_true",
                   help="足迹相交也并行（记 history）")
    p.add_argument("--impl-session-from", metavar="WI",
                   help="显式复用前序工作项的实施会话（默认 fork；失败回落新会话）")
    p.add_argument("--verify-session-from", metavar="WI",
                   help="显式复用前序工作项的验收会话（默认 fork；失败回落新会话）")

    p = sub.add_parser("suggest", help="推荐可复用的前序工作项会话（不自动复用）")
    p.add_argument("--project", required=True, help="项目 id")
    p.add_argument("--kind", choices=["impl", "verify"], default="impl",
                   help="推荐实施/验收会话")
    p.add_argument("--model", help="目标模型（只推荐兼容模型）")
    p.add_argument("--effort", help="目标 effort（只推荐兼容强度）")
    p.add_argument("--limit", type=int, default=5, help="候选数量（1–10）")

    sub.add_parser("ls", help="列工作项（一行一个）")

    p = sub.add_parser("show", help="工作项详情")
    p.add_argument("wid")

    p = sub.add_parser("decide", help="主管判断（needs_judgment 时）")
    p.add_argument("wid")
    p.add_argument("action", choices=["continue", "rework", "integrate", "cancel"])
    p.add_argument("--text", help="继续的说明 / 返工要点")
    p.add_argument("--target", choices=["impl", "verify"],
                   help="continue 的说明投给谁（缺省按判定来源；反馈 e1d5eae0："
                        "写给实施方的话别靠默认值，显式指名）")

    p = sub.add_parser("cancel", help="取消工作项（排队中/实施中等任何非终态）")
    p.add_argument("wid")

    a = ap.parse_args(argv)
    dp = _client(a)
    try:
        if a.wi_cmd == "suggest":
            query = "?projectId=%s&kind=%s&limit=%d" % (
                a.project, a.kind, a.limit)
            if a.model:
                query += "&model=" + urllib.parse.quote(a.model)
            if a.effort:
                query += "&effort=" + urllib.parse.quote(a.effort)
            rows = _request(dp, "GET", "/api/workitems/session-suggestions" + query).get("suggestions") or []
            if not rows:
                print("没有可复用的前序会话。")
            for row in rows:
                print("%s  %-28s %s · %s · %s" % (
                    row.get("workItemId"), (row.get("title") or "")[:28],
                    row.get("mode"), row.get("model") or "?",
                    row.get("reason") or ""))
            return 0
        if a.wi_cmd == "new":
            if bool(a.spec) == bool(a.spec_text):
                print("错误：--spec 与 --spec-text 必须二选一（远端项目/仓库外规格用 --spec-text，- 读 stdin）",
                      file=sys.stderr)
                return 2
            body = {"projectId": a.project,
                    "implModel": a.impl, "verifyModel": a.verify,
                    "implEffort": a.impl_effort or "",
                    "verifyEffort": a.verify_effort or "",
                    "footprint": a.footprint,
                    "forceParallel": a.force_parallel,
                    "implSessionFrom": a.impl_session_from or "",
                    "verifySessionFrom": a.verify_session_from or ""}
            if a.spec_text:
                body["specText"] = (_readStdinUtf8() if a.spec_text == "-"
                                    else a.spec_text)
            else:
                # MSYS 会把 /mnt 之类的路径改写到 Git 安装目录下，先还原再发
                body["specPath"] = _unmangle(a.spec)
            if a.title:
                body["title"] = a.title
            try:
                out = _request(dp, "POST", "/api/workitems", body)
            except DeskportError as e:
                print("派工失败：%s" % e, file=sys.stderr)
                if a.spec and not a.spec_text:
                    print("提示：规格路径是 %s——若项目在远端执行点上，仓库内的路径服务端会经节点读回；"
                          "仓库外的规格请用 --spec-text（- 读 stdin）传全文。在 Git Bash 里跑时 "
                          "/mnt 之类的路径会被 MSYS 改写到 Git 安装目录下，已自动还原；仍失败就"
                          "先 scp 到本机再用 --spec。"
                          % a.spec, file=sys.stderr)
                return 1
            w = out.get("workItem") or {}
            print("%s  %s  %s" % (w.get("id"), w.get("title") or "",
                                  STAGE_TEXT.get(w.get("stage"), "")))
            if w.get("state") == "queued":
                print("已排队：等 %s（共享 %s）"
                      % (w.get("queuedFor") or "?", "、".join(w.get("queuedShare") or [])))
            for kind, label in (("impl", "实施"), ("verify", "验收")):
                src = w.get("%sSessionSource" % kind) or {}
                if src:
                    print("%s会话：%s%s" % (
                        label, src.get("mode") or "new",
                        ("（来源 %s）" % src.get("workItemId")) if src.get("workItemId") else ""))
            return 0
        if a.wi_cmd == "ls":
            for w in _request(dp, "GET", "/api/workitems").get("workItems") or []:
                print(_row(w))
            return 0
        if a.wi_cmd == "show":
            w = _request(dp, "GET", "/api/workitems/%s" % a.wid).get("workItem") or {}
            print(json.dumps(w, ensure_ascii=False, indent=1))
            return 0
        if a.wi_cmd == "decide":
            body = {"action": a.action, "text": a.text or ""}
            if a.target:
                body["target"] = a.target
            out = _request(dp, "POST", "/api/workitems/%s/decision" % a.wid, body)
            w = out.get("workItem") or {}
            print("%s -> %s（%s）" % (a.wid, w.get("state") or "",
                                     STAGE_TEXT.get(w.get("stage"), "")))
            return 0
        if a.wi_cmd == "cancel":
            # 排队中的工作项不走 decision（queued 不是 needs_judgment，
            # decide 会 409）——POST /cancel 任何非终态都能收（反馈 9edc39eb）
            _request(dp, "POST", "/api/workitems/%s/cancel" % a.wid, {})
            w = _request(dp, "GET", "/api/workitems/%s" % a.wid).get("workItem") or {}
            print("%s -> %s（%s）" % (a.wid, w.get("state") or "",
                                     STAGE_TEXT.get(w.get("stage"), "")))
            return 0
    except DeskportError as e:
        print("wi: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
