# -*- coding: utf-8 -*-
"""任务审批边界（R4-1/R4-2）：policy 校验与工具调用判定。

纯函数、无 Flask 依赖；调用方（tasks_runner 审批漏斗）在挂起人工审批前
先走 evaluate()——allow/deny 自动落卡，ask 才推 permission_request。

判定顺序（反馈 R4-1 规格 + 安全补充）:
    0. policy.allowBackground 缺省 false：工具参数带 run_in_background: true
       → deny（rule=background，R5-7 幽灵审批循环的源头；policy 缺省时
       evaluate 不会被调用，行为不变）；
    1. 命令段命中 denyCommands → ask（deny 的语义是"强制人工"）；
    1b. 命令段/文件工具路径命中敏感文件 → ask；命令含疑似 secret 参数
        → deny（rule=danger:secret-arg:*，阻止 inbox 自动批准）；
    1c. 命令含未闭合 heredoc（<<TAG 找不到终止行）→ ask
        （rule=danger:heredoc）：`cat <<EOF & rm -rf y` 里 & 之后的命令
        bash 实测会执行，而剩余文本不可判定，整条不猜（四验返工；闭合
        heredoc 的既有行为不变，见 task_policy_pipe.stripHeredocs）；
    2. 危险模式（ask，即使段首命中 allowCommands）：
       - 原始命令里（单引号内除外）出现 $( 或反引号——双引号不保护命令替换；
       - 剔除引号内容与豁免项（2>&1、>/dev/null、2>/dev/null、1>/dev/null）
         之后仍存在输出重定向 >；
       - find 的 -exec / -delete；xargs 后面跟非只读命令（含 xargs 悬空）；
       - 按名字批量杀进程：taskkill /IM、taskkill /F /T、Stop-Process
         -Name、Get-Process … | Stop-Process（管道无 -Name）、pkill、
         killall（L5；按 PID 结束不受影响；Git Bash 的 //IM 双斜杠写法
         同样命中）；
    3. 只读工具（kind=read 或名称白名单）→ allow；
    4. execute：剔除引号后按 && || | ; 裸 `&`（bash 后台分隔符，两侧都执行
       ——三验返工）与换行拆段，每段都命中任一 allowCommands → allow；管道
       下游只读消费段（`|` 右侧 head/tail/grep/wc/sort/uniq 且只带普通参数）
       豁免逐段命中，上游段仍须整段命中（`cd "<工作区>" && python deskport/…
       2>&1 | head -40` 不该挂；`rm -rf x | head` 照旧 ask；消费段允许带
       2>/dev/null / 2>&1，其它重定向不豁免）；
    4b. 二次返工（主控拍板）：policy 带 readonlyRoots（一键托管主管：工作区
       + 项目目录 cwd）时，每段都是边界内的只读命令（cat/type/head/tail/
       ls/dir/find/grep/rg/wc/file/stat，旗标只在 task_policy_readonly 的
       FLAGS 白名单表内）且所有路径参数（含 cd 目标）realpath 解析后落在
       根内 → allow（rule=readonly-roots）；解析结果再查敏感文件（8.3 短名
       /链接后的 .agent-token 也逃不掉）；越界/表外旗标/% $ ~ ` ! 不放行；
    5. 写文件工具（edit/delete）的路径（审批请求带出的 paths——Edit/Write 的
       diff 块实测只有 path、args 里没有 + 参数里的路径）全部落在 allowPaths
       下 → allow；
    6. 其余按 default（ask/allow/deny）。
"""
import json
import os
import re

from modules import task_policy_pipe
from modules.task_policy_readonly import (ENV_DUMP_RES, SECRET_ARG_RES,
                                         SENSITIVE_FILE_RE, segmentsReadonly, underAny)

READONLY_KINDS = {'read'}
WRITE_KINDS = {'edit', 'delete'}
# 真实 Kimi 的 request_permission.toolCall 常不带 kind——按工具名兜底
# （真实事件形状：title='Edit'，args={'new_string','old_string','path'}）
WRITE_NAMES = re.compile(r'^(edit|write|multiedit|notebookedit|apply[_-]?patch|'
                         r'str[_-]?replace|replace)\b', re.I)
READONLY_NAMES = re.compile(r'^(read|grep|glob|ls|search|view|todowrite)\b', re.I)
READONLY_XARGS = {'cat', 'head', 'tail', 'grep', 'ls', 'wc', 'file', 'stat',
                  'find', 'echo', 'xargs'}
PATH_KEYS = ('path', 'file_path', 'file', 'notebook_path', 'target')
DANGER_SUBST = re.compile(r'\$\(|`')
STRIP_DQ = re.compile(r'"[^"]*"')
STRIP_SQ = re.compile(r"'[^']*'")
REDIRECT_EXEMPT = ('2>&1', '>/dev/null', '2>/dev/null', '1>/dev/null')
FIND_UNSAFE = re.compile(r'(?:^|[\s;&|])-(?:exec|delete)\b')
XARGS = re.compile(r'\bxargs\b')
FIRST_WORD = re.compile(r'^\s*([A-Za-z_][\w.-]*)')
CD_RE = re.compile(r'\bcd\s+(?:"([^"]+)"|\'([^\']+)"?|([^\s;&|]+))', re.I)
# L5 内建询问（批次 L）：按名字批量杀进程——taskkill /IM、taskkill /F /T、
# Stop-Process -Name、Get-Process … | Stop-Process（管道、无 -Name）、
# pkill、killall。共同点是作用于「非本任务启动的进程树」（2026-11-15 事故：
# 执行方 taskkill 掉所有 Edge）。按 PID 结束进程（taskkill /PID 1234、
# Stop-Process -Id 1234）不命中任何一条，不受影响。Git Bash（MSYS）会把
# /IM 改写传成 //IM——开关参数正则一律 `/{1,2}`，双斜杠写法同样命中
# （返工：//IM 曾整条绕过高危询问）。
# 启发式（文档已声明）：宁多问——引号内文本同样参与匹配，藏起来的参数
# 一样危险；同一行内 /F 与 /T 任意顺序都算。
KILL_BY_NAME_RES = (
    (re.compile(r'\btaskkill\b[^\r\n]*?\s/{1,2}IM\b', re.I), 'taskkill /IM'),
    (re.compile(r'\btaskkill\b[^\r\n]*?\s/{1,2}F\b[^\r\n]*?\s/{1,2}T\b'
                r'|\btaskkill\b[^\r\n]*?\s/{1,2}T\b[^\r\n]*?\s/{1,2}F\b', re.I),
     'taskkill /F /T'),
    (re.compile(r'\bStop-Process\b[^\r\n]*?-Name\b', re.I), 'Stop-Process -Name'),
    (re.compile(r'\bGet-Process\b[^\r\n]*?\|\s*Stop-Process\b', re.I),
     'Get-Process | Stop-Process'),
    (re.compile(r'(?:^|[\s;&|(])pkill\b', re.I), 'pkill'),
    (re.compile(r'(?:^|[\s;&|(])killall\b', re.I), 'killall'),
)

DEFAULT_POLICY = {'allowPaths': [], 'allowCommands': [], 'denyCommands': [],
                  'default': 'ask', 'timeoutSec': None, 'allowBackground': False}


def _strList(value, cap, length, label):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > cap:
        raise ValueError('%s 必须是数组且不超过 %d 项' % (label, cap))
    out = []
    for item in value:
        text = str(item or '').strip()
        if not text:
            continue
        if len(text) > length:
            raise ValueError('%s 单项过长（≤%d 字符）' % (label, length))
        out.append(text)
    return out


def validatePolicy(policy):
    """校验并归一 policy；非法抛 ValueError（消息指出哪一项）。"""
    if policy in (None, {}):
        return {}
    if not isinstance(policy, dict):
        raise ValueError('policy 必须是对象')
    allowPaths = _strList(policy.get('allowPaths'), 20, 500, 'allowPaths')
    default = str(policy.get('default') or 'ask').lower()
    if default not in ('ask', 'allow', 'deny'):
        raise ValueError("policy.default 只能是 ask / allow / deny")
    timeoutSec = policy.get('timeoutSec')
    if timeoutSec is not None:
        try:
            timeoutSec = int(timeoutSec)
        except (TypeError, ValueError):
            raise ValueError('policy.timeoutSec 必须是非负整数（0=不超时）')
        if timeoutSec < 0:
            raise ValueError('policy.timeoutSec 必须是非负整数（0=不超时）')
    allowCommands = []
    for pattern in _strList(policy.get('allowCommands'), 30, 300, 'allowCommands'):
        try:
            re.compile(pattern)
        except re.error as e:
            raise ValueError('allowCommands 含非法正则 %r: %s' % (pattern, e))
        allowCommands.append(pattern)
    denyCommands = []
    for pattern in _strList(policy.get('denyCommands'), 30, 300, 'denyCommands'):
        try:
            re.compile(pattern)
        except re.error as e:
            raise ValueError('denyCommands 含非法正则 %r: %s' % (pattern, e))
        denyCommands.append(pattern)
    hardDeny = [p for p in _strList(policy.get('hardDenyCommands'), 30, 300, 'hardDenyCommands') if re.compile(p)]
    out = {'allowPaths': allowPaths, 'allowCommands': allowCommands, 'denyCommands': denyCommands,
           'hardDenyCommands': hardDeny, 'default': default, 'timeoutSec': timeoutSec,
           'allowBackground': bool(policy.get('allowBackground'))}
    if isinstance(policy.get('readonlyRoots'), list):
        out['readonlyRoots'] = _strList(policy.get('readonlyRoots'), 20, 500, 'readonlyRoots')
    return out


def _pathsInArgs(args):
    if isinstance(args, dict):
        for key in PATH_KEYS:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                yield value.strip()
    elif isinstance(args, str):
        for m in re.finditer(r'[A-Za-z]:[\\/][^\s"\']+|/[^\s"\']+', args):
            yield m.group(0)


def permissionPaths(params):
    """审批请求里可判定的文件路径（Edit/Write 用）。

    来源（2026-11-13 实测 kimi 2.5.3）：request_permission.toolCall 没有
    rawInput / locations，Edit 的目标路径在 content[] 的 diff 块
    `{"type":"diff","path":"E:/.../x.py",...}`；ACP 规范的 locations[].path
    也收下。节点侧已抽好的 `paths` 优先合并。去重保序。
    """
    paths = []

    def add(value):
        if isinstance(value, str):
            text = value.strip()
            if text and text not in paths:
                paths.append(text)

    if not isinstance(params, dict):
        return paths
    for value in params.get('paths') or []:
        add(value)
    tool = params.get('toolCall') or {}
    if isinstance(tool, dict):
        for block in tool.get('content') or []:
            if isinstance(block, dict):
                add(block.get('path'))
        for loc in tool.get('locations') or []:
            if isinstance(loc, dict):
                add(loc.get('path'))
    return paths


def _commandText(args):
    if isinstance(args, dict):
        return str(args.get('command') or '')
    if isinstance(args, str):
        return args
    return ''


def _firstWord(segment):
    m = FIRST_WORD.match(segment)
    return m.group(1).lower() if m else ''


def _cdTarget(cmd):
    """命令里第一个 `cd <目录>` 的目标；POSIX 风格 /e/x 转成 E:\\x。"""
    m = CD_RE.search(cmd)
    if not m:
        return ''
    d = next((g for g in m.groups() if g), '').strip('"\'')
    if not d:
        return ''
    if re.match(r'^[A-Za-z]:', d) or d.startswith('\\\\'):
        return d
    if re.match(r'^/[A-Za-z](/|$)', d):
        return d[1].upper() + ':' + d[2:].replace('/', '\\')
    return d


def _redirectTargets(cmd):
    """扫描重定向目标（含 `>>`、双/单引号目标）；单引号内整体是数据。

    调用前 `$( `/反引号已由调用方拦截，`2>&1` 等豁免项已剔除。
    返回 [(target, append)]；扫描不到目标时返回空——调用方按 ask 处理。
    """
    targets = []
    i, n = 0, len(cmd)
    inTarget = False
    buf = ''
    append = False
    inSQ = inDQ = False
    while i < n:
        ch = cmd[i]
        if inTarget:
            if inDQ:
                if ch == '"':
                    targets.append((buf, append))
                    buf = ''
                    inTarget = False
                    inDQ = False
                else:
                    buf += ch
                i += 1
                continue
            if ch == "'":
                i += 1
                continue
            if ch in ' \t':
                if buf:
                    targets.append((buf, append))
                    buf = ''
                inTarget = False
            elif ch in ';&|<':
                if buf:
                    targets.append((buf, append))
                    buf = ''
                inTarget = False
                continue
            else:
                buf += ch
            i += 1
            continue
        if inSQ:
            if ch == "'":
                inSQ = False
            i += 1
            continue
        if ch == '"':
            inDQ = not inDQ
            i += 1
            continue
        if ch == '>':
            j = i + 1
            append = bool(j < n and cmd[j] == '>')
            i = j + 1 if append else j
            while i < n and cmd[i] in ' \t':
                i += 1
            inTarget = True
            buf = ''
            continue
        i += 1
    if buf:
        targets.append((buf, append))
    return targets


def _wantsBackground(args):
    """工具参数是否要求后台执行（R5-7）：run_in_background 为真值。
    真实链路里参数可能是对象，也可能是 JSON 字符串（tool_call 原文）。"""
    if isinstance(args, dict):
        return bool(args.get('run_in_background'))
    if isinstance(args, str):
        text = args.strip()
        if text[:1] in ('{', '['):
            try:
                parsed = json.loads(text)
            except ValueError:
                return False
            return isinstance(parsed, dict) and bool(parsed.get('run_in_background'))
    return False


def killByNameHit(args):
    """命中按名字批量杀进程的内建询问规则（L5）→ 形态名，否则 ''。

    只认命令文本（_commandText）：Read/Edit 等非命令工具没有命令，直接不
    命中。按 PID 结束（taskkill /PID、//PID、Stop-Process -Id）不命中。
    """
    cmd = _commandText(args)
    if not cmd.strip():
        return ''
    for pattern, label in KILL_BY_NAME_RES:
        if pattern.search(cmd):
            return label
    return ''


def evaluate(policy, kind='', name='', args=None, cwd=None, paths=None):
    """按 policy 判定一次工具调用。

    paths：审批请求里显式给出的目标路径（Edit/Write 的 diff/locations，
    见 permissionPaths）——真实 Kimi 的 args 里没有 path，只看 args 会让
    allowPaths 永远匹配不上。

    返回 (decision, rule)：decision ∈ allow/ask/deny；rule 供 auto_approved/
    auto_denied 事件与审计追溯。ask 永远是安全侧——拿不到参数、解析失败、
    命中 deny 都导向 ask。
    """
    cmd = _commandText(args)
    if policy.get('resumeGuard') == 'readonly':
        from modules import task_resume_guard
        return task_resume_guard.evaluateReadonly(kind, name, cmd)
    explicitPaths = [str(p).strip() for p in (paths or []) if str(p).strip()]
    if not policy.get('allowBackground') and _wantsBackground(args):
        return 'deny', 'background'
    allowPaths, default = policy.get('allowPaths') or [], policy.get('default') or 'ask'
    allowRes = [re.compile(p) for p in policy.get('allowCommands') or []]
    denyRes, hardDenyRes = [re.compile(p) for p in policy.get('denyCommands') or []], [re.compile(p) for p in policy.get('hardDenyCommands') or []]

    segments = None
    if cmd.strip():
        cmdNoHeredoc = task_policy_pipe.stripHeredocs(cmd)
        if cmdNoHeredoc is None:
            # 四验返工（必须修）：heredoc 找不到终止行——`cat <<EOF &
            # rm -rf y` 里分隔符之后的命令 bash 实测会执行，而剩余文本
            # 不可判定，整条 ask，不猜
            return 'ask', 'danger:heredoc'
        outsideSingle = STRIP_SQ.sub('', cmdNoHeredoc)
        if DANGER_SUBST.search(outsideSingle):
            return 'ask', 'danger:command-substitution'
        # L5：按名字批量杀进程——内建询问压过 allowCommands/default（一律 ask）
        if killByNameHit(args):
            return 'ask', 'danger:kill-by-name'
        for pattern, label in ENV_DUMP_RES + SECRET_ARG_RES:
            if pattern.search(cmdNoHeredoc):
                return ('deny' if label.startswith('secret-arg:') else 'ask'), 'danger:' + label
        # 敏感路径按未剥引号原文先查——引号里的路径会被 stripped 剥掉，
        # 若等 segments 才查，allowCommands:^ 会先放行（反馈 415ffdb8：
        # cat "/.../deskport-agent-node/x.py" 实测绕过）。heredoc 已在
        # cmdNoHeredoc 阶段剥除，不会把文档内容当命令。
        if any(r.search(cmdNoHeredoc) for r in SENSITIVE_FILE_RE):
            return 'ask', 'deny:sensitive-file'
        stripped = STRIP_DQ.sub('', STRIP_SQ.sub('', cmdNoHeredoc))
        for exempt in REDIRECT_EXEMPT:
            stripped = stripped.replace(exempt, '')
        if '>' in stripped:
            # 重定向写改进（R4-2b）：目标全部落在 allowPaths 内（相对路径按
            # 命令里 cd 的目录或任务 cwd 解析，解析不出 → ask）时不再一刀切
            # ask；命令本身仍要走 allowCommands 判定
            targets = _redirectTargets(cmdNoHeredoc)
            base = _cdTarget(cmdNoHeredoc) or str(cwd or '')
            resolved = []
            for target, _append in targets:
                p = target.replace('/', '\\')
                if not re.match(r'^[A-Za-z]:[\\/]', p):
                    if not base or p.startswith('~'):
                        return 'ask', 'danger:redirect'
                    p = os.path.normpath(os.path.join(base, p))
                resolved.append(p)
            if not resolved or not all(underAny(p, allowPaths) for p in resolved):
                return 'ask', 'danger:redirect'
        if FIND_UNSAFE.search(stripped):
            return 'ask', 'danger:find'
        segments = [s for s, _ in task_policy_pipe.splitSegments(stripped)]
        if XARGS.search(stripped):
            # xargs 的消费命令：同段后继词，或（悬空时）下一个段的首词；
            # 拿不到消费命令、或消费命令非只读 → ask
            after = stripped[XARGS.search(stripped).end():]
            consumer = _firstWord(after)
            if not consumer and segments:
                idx = next((i for i, s in enumerate(segments)
                            if XARGS.search(s)), None)
                if idx is not None and idx + 1 < len(segments):
                    consumer = _firstWord(segments[idx + 1])
            if consumer not in READONLY_XARGS:
                return 'ask', 'danger:xargs'
        if any(r.search(seg) for seg in segments for r in hardDenyRes): return 'deny', 'hard-deny:command'
        if any(r.search(seg) for seg in segments for r in denyRes): return 'ask', 'deny:command'
    else:
        # 非命令工具（Read/Edit/Grep 等）：路径参数命中敏感文件同样 ask
        argsText = args if isinstance(args, str) \
            else ' '.join(list(_pathsInArgs(args)) + explicitPaths)
        if argsText and any(r.search(argsText) for r in SENSITIVE_FILE_RE):
            return 'ask', 'deny:sensitive-file'

    if kind in READONLY_KINDS or READONLY_NAMES.match(name or ''):
        return 'allow', 'read-only'

    if cmd.strip() and segments and allowRes:
        # 批次 A 返工：管道下游的只读消费段豁免逐段命中（主管的自然形状
        # `cd "<工作区>" && python deskport/deskport.py --help 2>&1 | head -40`
        # 不该整体挂起等人工）；上游段仍须整段命中 allowCommands
        if task_policy_pipe.segmentsAllowed(stripped, cmdNoHeredoc, allowRes):
            return 'allow', 'allowCommands'

    if cmd.strip() and policy.get('readonlyRoots') \
            and not any(r.search(cmdNoHeredoc) for r in SENSITIVE_FILE_RE):
        # 批次 A 二次返工（主控拍板）：托管主管边界内的只读命令自动放行
        # （cat/ls/grep/find… 的路径参数全在工作区或项目目录内）。敏感
        # 文件按未剥引号原文再查一遍——引号里的 .agent-token 剥引号的
        # segments 判定看不见，不能漏进白名单
        roots = [str(r).strip() for r in policy['readonlyRoots']
                 if str(r or '').strip()]
        if roots:
            ok, sensitive = segmentsReadonly(cmdNoHeredoc, str(cwd or ''), roots)
            if sensitive:   # realpath 展开 8.3/符号链接后命中敏感文件
                return 'ask', 'deny:sensitive-file'
            if ok:
                return 'allow', 'readonly-roots'

    if kind in WRITE_KINDS or WRITE_NAMES.match(name or ''):
        writePaths = explicitPaths + list(_pathsInArgs(args))
        if writePaths and all(underAny(p, allowPaths) for p in writePaths):
            return 'allow', 'allowPaths'

    return default, 'default'
