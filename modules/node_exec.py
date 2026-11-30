# -*- coding: utf-8 -*-
"""执行点命令通道（平台内部）：按执行点名字在对应机器上跑命令。

工作项流水线在「远端项目」上要跑 git / 门禁 / 测试（批次 REMOTE）。这些命令
必须落在项目 node 那台机器上，而不是 hub。本模块把「node → SSH 通道」收成
一处，工作项各模块只认 node 名字，不再各自去碰 agent_api 的 HTTP 面。

为什么需要它：agent_api 已经有 `/api/agent/ssh/exec`（智能体面的 HTTP 端点），
但平台作业不该自己发 HTTP 绕回本机，也不该把私有助手分散引用——统一在这里
做一次，私有缝只登记一条（tools/structure_data.py 的 PRIVATE_SEAM_ALLOWED）。

输出语义与 workitem_git 一致：(exit, text)，超时算失败。
"""
import base64
import shlex

MAX_OUT = 64 * 1024


def _text(value):
    """_execOnHost 给的是 bytes（stdout/stderr 原始字节），统一解成 str。"""
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    return value or ''


def _host(node):
    from modules.agent_api import resolveHost       # noqa: PLC2701 见模块说明
    return resolveHost(node)


def hostOf(node):
    """执行点 → SSH 主机条目；不存在返回 None（校验期用它判断 node 合法性）。"""
    return _host(node)


def run(node, command, timeout=30, cwd=''):
    """在 node 上执行一条 shell 命令；返回 (exit, out)。SSH 不通抛 RuntimeError。"""
    from modules.agent_api import _execOnHost       # noqa: PLC2701 见模块说明
    host = _host(node)
    if host is None:
        raise RuntimeError('执行点不存在: %s' % node)
    result = _execOnHost(host, command, timeout, cwd or '')
    out = (_text(result.get('out')) + _text(result.get('err')))[-MAX_OUT:]
    if result.get('timedOut'):
        return 'timeout', out
    return result.get('exit'), out


def git(node, repo, args, timeout=120):
    """在 node 的 repo 里跑 git（参数逐个 shlex.quote）；返回 (exit, out)。"""
    command = 'git -C %s %s' % (shlex.quote(repo),
                                ' '.join(shlex.quote(str(a)) for a in args))
    return run(node, command, timeout)


def probeRepo(node, path):
    """远端仓库探活：目录存在且是 git 仓库。返回 (ok, 说明)。"""
    command = ('test -d {0} && test -d {0}/.git && echo __repo_ok__'
               .format(shlex.quote(path)))
    try:
        code, out = run(node, command, 12)
    except RuntimeError as e:
        return False, '连不上执行点 %s: %s' % (node, e)
    if '__repo_ok__' in out:
        return True, ''
    return False, ('远端仓库不可用: %s（目录或 .git 不存在；exit=%s %s）'
                   % (path, code, out[-200:]))


def writeText(node, path, text):
    """把文本写到 node 上的文件（base64 传输，避开引号/换行/中文转义）。"""
    blob = base64.b64encode((text or '').encode('utf-8')).decode('ascii')
    directory = path.rsplit('/', 1)[0] or '/'
    command = ("mkdir -p {d} && printf %s '{b}' | base64 -d > {p}"
               .format(d=shlex.quote(directory), b=blob, p=shlex.quote(path)))
    return run(node, command, 30)


def readText(node, path):
    """读 node 上的文本文件（base64 回传，与 writeText 对称）。

    返回 (0, text)；文件不存在/读不了返回 (exit, '')——调用方据此给错误。
    只用于小文件（规格全文 ≤8KB）：run 的输出上限 64KB，超了会静默截断。
    """
    command = 'base64 {p}'.format(p=shlex.quote(path))
    code, out = run(node, command, 30)
    if code != 0:
        return code, ''
    try:
        return 0, base64.b64decode(''.join(out.split())).decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return 1, ''


def appendLine(node, path, line):
    """往 node 上的文件追加一行（用于 worktree 的 .git/info/exclude）。"""
    directory = path.rsplit('/', 1)[0] or '/'
    command = ('mkdir -p {d} && printf %s\\\\n {l} >> {p}'
               .format(d=shlex.quote(directory), l=shlex.quote(line),
                       p=shlex.quote(path)))
    return run(node, command, 20)
