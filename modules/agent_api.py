# -*- coding: utf-8 -*-
"""智能体 API — 给外部 AI 程序的机器接口（令牌认证，非交互式执行 + 主机）。

认证:
    请求头 X-Agent-Token 或 Authorization: Bearer <token>，
    与 config.json agentTokens[].tokenHash（SHA-256）比对；未命中一律 401。
    浏览器 Cookie 登录态同样放行（供面板 UI 未来复用）。
    联邦令牌（X-Deskport-Token 命中本机 federationToken）同样可作为智能体
    令牌：scope 视作 full，审计记「联邦:<来源>」（批次 FD）。命中顺序:
    内置 agentTokens → 设备令牌 → 联邦令牌——内置优先，同一值同时配成
    两种令牌时身份以内置令牌留痕，不出现歧义命名。
    令牌 scope: agentTokens[].scopes 白名单；没写 = 全权（向后兼容）；可选
    capabilities 字段（scopes 的超集）优先。判定收敛到 modules/capability.py
    的 decide（批次 H），本模块只留 scope 门 → 查询的翻译。
    现有端点要求 full，手机上传要求 upload，转发任务要求 share，
    往远端执行点投附件还要求 upload_remote（node=local 不需要）；
    越权 403 {"error","need"}。

端点:
    GET /api/agent/hosts（只含 id/name/host/port，无凭据）；POST /api/agent/ssh/exec（node/host 同义见 nodeArg）

配套路由（蓝图同源, 在 app.py 显式登记）:
    modules/agent_sftp.py          SFTP list/get/put（错误码、分块、原子写）
    modules/agent_sftp_write.py    SFTP delete/mkdir/rename（跨机投递内部通道）
    modules/agent_sessions.py      持久会话（bash 常驻通道）
    modules/agent_local.py         Deskport 本机作为内置主机（全等价）
    modules/agent_upload.py        手机分享上传（scope=upload）
    modules/agent_share.py         手机转发文件交给执行方（scope=share）
    modules/agent_skills.py        技能清单/原文分发（自举入口）
    modules/agent_skill_files.py   技能包附件（客户端/驱动/协作原则，同一套自举）
    modules/agent_handbook.py      公开接入手册 /api/agent/handbook（无需令牌）
    modules/agent_tools.py         公开工具箱 /api/agent/tools 与整包 /api/agent/skill.zip（无需令牌）
    modules/device_auth.py         设备登录（App 密码换 upload+share 设备令牌, 自吊销）

审计: 每次调用写 events（agent.exec / agent.sftp.* / agent.task.*）；
exec/sftp 的 detail 带 [令牌名] 前缀, task/upload 的 target 即令牌名,
联邦来源一律记「联邦:<来源>」（federationTokenName）。
安全: 插件安全模型同档——外部智能体 = 可信代码；危险命令审批是后续增强项。
"""
import base64
import hashlib
import hmac
import re
import shlex
import time

import paramiko
from flask import Blueprint, jsonify, request
from urllib.parse import unquote

import config
from modules import capability, events
from modules import ssh_hosts as hosts

DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 600
MAX_OUTPUT_BYTES = 2 * 1024 * 1024

blueprint = Blueprint('agent', __name__)


# ---------------------------------------------------------------- 令牌

SCOPE_FULL = 'full'
SCOPE_UPLOAD = 'upload'
SCOPE_SHARE = 'share'   # 手机「转发文件交给执行方」：投暂存区 + 建任务/追消息
SCOPE_UPLOAD_REMOTE = 'upload_remote'   # 往远端执行点投附件（share 的第三层）


def tokenHash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def agentHasScope(agent, scope):
    """令牌是否持有 scope。判定走 capability.decide（批次 H），语义与老
    白名单逐字一致：没写 scopes（或为空列表）= 全权；显式 'full' 同样全权；
    写了 scopes 则精确匹配。scope 门 → 能力查询的映射在 capability.py
    （SCOPE_QUERIES），与 scopes → capabilities 映射同一处，别散落。"""
    return capability.tokenAllows(agent, scope)


def onBehalfOfKwargs(agent):
    """on_behalf_of 关键字（批次 H）：令牌条目带 onBehalfOf（代表谁）时才传。
    没带的调用点与老形状逐字一致（events.log 缺省空串，不破坏现有解析）。"""
    who = str((agent or {}).get('onBehalfOf') or '').strip()
    return {'on_behalf_of': who} if who else {}


def scopeDenied(agent, scope):
    """scope 不满足时返回 403 应答；满足返回 None。

    供无逐端点守卫的入口（authGuard 的 /api/tasks*）复用；越权尝试写审计，
    记令牌名与所需 scope。"""
    if agentHasScope(agent, scope):
        return None
    events.log('agent.scope', agent.get('name') or '', 'deny',
               'need=%s' % scope, request.remote_addr)
    return jsonify({'error': '令牌无此权限', 'need': scope}), 403


def _tokenFromRequest():
    token = (request.headers.get('X-Agent-Token') or '').strip()
    if not token:
        auth = request.headers.get('Authorization') or ''
        if auth.startswith('Bearer '):
            token = auth[7:].strip()
    if not token:
        # 联邦令牌通道（批次 FD）：中枢转发/直连都带这个头
        token = (request.headers.get('X-Deskport-Token') or '').strip()
    return token


def federationTokenName():
    """联邦来源名（审计留痕用）: X-Deskport-From（中枢自报身份, 百分号
    编码）优先，缺省回退来源 IP。"""
    given = unquote(request.headers.get('X-Deskport-From') or '').strip()
    return '联邦:' + (given or request.remote_addr or 'unknown')


def agentFromRequest():
    """返回命中的令牌条目；未命中返回 None。

    命中顺序（批次 FD）: 内置 agentTokens → 设备令牌 → 联邦令牌。
    内置令牌优先: 同一值若同时配成 agentToken 与 federationToken,
    身份以内置令牌的 name 留痕, 不会出现"联邦来源"的歧义命名。
    """
    token = _tokenFromRequest()
    if not token:
        return None
    digest = tokenHash(token)
    for item in config.getAgentTokens():
        stored = str(item.get('tokenHash') or '')
        if stored and hmac.compare_digest(stored, digest):
            return dict(item)
    # 设备令牌（App 密码换发, kind='device', 固定 upload）独立存储在
    # devices.json, 经同一入口鉴权: upload 放行, full 端点照常 403。
    from modules import device_auth
    agent = device_auth.agentFromDevices(digest)
    if agent is not None:
        return agent
    # 联邦令牌（X-Deskport-Token 命中本机 federationToken）= 本机 API 的
    # 完整控制权, 同样可作智能体令牌: 合成条目 kind='federation'、
    # scopes=['full'], 审计记「联邦:<来源>」。federationToken 明文存
    # config（setFederationToken 热改即时生效）, 只能常量比较; 留空
    # （关闭联邦）时恒不命中。
    fedToken = config.getFederationToken()
    if fedToken and hmac.compare_digest(token, fedToken):
        return {'id': 'federation', 'name': federationTokenName(),
                'kind': 'federation', 'scopes': [SCOPE_FULL]}
    return None


def auditAgentAction(agent, action, target, result, detail):
    """exec/sftp 审计: detail 前缀带令牌名（联邦来源记「联邦:<来源>」），
    事后追责能看出请求经哪条令牌通道发起（批次 FD）。

    on_behalf_of（批次 H）：令牌条目带 onBehalfOf（代表谁）时写进事件；
    没有就不传——events.log 缺省空串，老日志解析不受影响。
    """
    name = str((agent or {}).get('name') or '').strip()
    if name:
        detail = '[%s] %s' % (name, detail)
    events.log(action, target, result, detail, request.remote_addr,
               **onBehalfOfKwargs(agent))


def requireAgentScope(scope=SCOPE_FULL):
    """守卫: 无有效令牌 401；令牌缺所需 scope 403；通过返回令牌条目。

    缺省要求 full——现有 /api/agent/* 端点（exec/sftp/sessions/skills）
    不改调用即收紧到全权令牌；新端点显式传自己的 scope（如上传=upload）。
    """
    agent = agentFromRequest()
    if agent is None:
        return None, (jsonify({'error': 'unauthorized (需要 X-Agent-Token)'}), 401)
    denied = scopeDenied(agent, scope)
    if denied is not None:
        return None, denied
    return agent, None


# ---------------------------------------------------------------- 主机解析

def resolveHost(nameOrId):
    entry = hosts.findHost(nameOrId)
    if entry is not None:
        return entry
    wanted = str(nameOrId or '').strip().lower()
    for item in hosts.repo.all():
        if str(item.get('name') or '').strip().lower() == wanted:
            return item
    return None


def nodeArg(data):
    """node 与 host 同义（批次 J）：优先 node，其次 host，缺省 local，冲突 400。"""
    node, host = (str(data.get(k) or '').strip() for k in ('node', 'host'))
    if node and host and node != host:
        return None, (jsonify({'error': 'node 与 host 冲突：二者同义，请只给一个'
                                          '（host 是旧名）'}), 400)
    return node or host or 'local', None


def unknownHostError():
    names = [h.get('name') or h.get('id') for h in _safeHosts()][:8]
    return jsonify({'error': '主机不存在', 'availableHosts': names}), 404


def _safeHosts():
    out = [{'id': i.get('id'), 'name': i.get('name'), 'host': i.get('host'),
            'port': i.get('port')} for i in hosts.repo.all()]
    # Deskport 本机也是一台主机（§7b 全等价）；agentLocalEnabled=false 时不出现
    from modules.agent_local import localEnabled, localHostEntry
    if localEnabled():
        out.append(localHostEntry())
    return out


# ---------------------------------------------------------------- 执行

def parseTimeoutSec(data):
    """timeoutSec 校验：缺省 30；非整数或越界(1–600)返回错误说明。"""
    raw = data.get('timeoutSec')
    if raw is None or raw == '':
        return DEFAULT_TIMEOUT, None
    if isinstance(raw, bool):
        return None, 'timeoutSec 必须是 1–600 的整数'
    if isinstance(raw, str):
        try:
            raw = int(raw.strip())
        except ValueError:
            return None, 'timeoutSec 必须是 1–600 的整数'
    if isinstance(raw, float):
        if raw != int(raw):
            return None, 'timeoutSec 必须是 1–600 的整数'
        raw = int(raw)
    if not isinstance(raw, int):
        return None, 'timeoutSec 必须是 1–600 的整数'
    if raw < 1 or raw > MAX_TIMEOUT:
        return None, 'timeoutSec 超出范围（1–%d）' % MAX_TIMEOUT
    return raw, None


def _buildExecScript(command, cwd):
    """把用户命令包进服务端可控的外壳（cd / UTF-8 locale / setsid 进程组）。

    用户命令经 base64 进入内层 eval——引号、heredoc、多行、NUL 之外的任意
    内容都不会破坏外壳语法；外壳每一行都是服务端固定文本，不拼接用户输入。
    setsid 让命令独立成进程组：超时可整组击杀；无 setsid 的系统退化为直跑。
    """
    b64 = base64.b64encode(command.encode('utf-8')).decode('ascii')
    inner = ('printf "__PID__%%s\\n" "$$"; '
             'eval "$(printf %%s %s | base64 -d)"' % b64)
    quoted = shlex.quote(inner)
    lines = ['export LANG=C.UTF-8 LC_ALL=C.UTF-8']
    if cwd:
        lines.append('cd -- ' + shlex.quote(cwd) + ' || exit')
    lines.append('if command -v setsid >/dev/null 2>&1; then')
    lines.append('  setsid -w bash -c ' + quoted)
    lines.append('else')
    lines.append('  bash -c ' + quoted)
    lines.append('fi')
    return '\n'.join(lines)


def _killRemoteGroup(transport, pid):
    """超时后整组击杀：先 TERM，1 秒后兜底 KILL（nohup 免被会话回收带走）。"""
    if not pid:
        return
    try:
        ch = transport.open_session(timeout=5)
        ch.exec_command(
            'kill -TERM -- -%d 2>/dev/null; '
            'nohup sh -c \'sleep 1; kill -KILL -- -%d 2>/dev/null\' '
            '>/dev/null 2>&1 &' % (pid, pid))
        time.sleep(0.15)
        ch.close()
    except Exception:
        pass


def _execOnHost(hostEntry, command, timeoutSec, cwd=''):
    """paramiko exec_command: 非 pty 通道, 轮询读双流, 到总时限掐断。

    stdin 立即 EOF（读 stdin 的命令不再挂起）；超时返回 exit=null 并整组
    击杀远端进程；stdout 里的 __PID__ 标记行是外壳产物，出参前剥离。
    """
    client = hosts.getConnection(hostEntry)
    transport = client.get_transport()
    channel = transport.open_session(timeout=10)
    channel.settimeout(1.0)
    channel.exec_command(_buildExecScript(command, cwd))
    channel.shutdown_write()
    stdoutBuf = bytearray()
    stderrBuf = bytearray()
    deadline = time.monotonic() + timeoutSec
    timedOut = False
    while True:
        got = False
        if channel.recv_ready():
            stdoutBuf += channel.recv(65536)
            got = True
        if channel.recv_stderr_ready():
            stderrBuf += channel.recv_stderr(65536)
            got = True
        if channel.exit_status_ready() and not channel.recv_ready() \
                and not channel.recv_stderr_ready():
            break
        if time.monotonic() >= deadline:
            timedOut = True
            pid = None
            m = re.search(rb'__PID__(\d+)\r?\n', bytes(stdoutBuf))
            if m:
                pid = int(m.group(1))
            _killRemoteGroup(transport, pid)
            break
        if not got:
            time.sleep(0.05)
    while channel.recv_ready():
        stdoutBuf += channel.recv(65536)
    while channel.recv_stderr_ready():
        stderrBuf += channel.recv_stderr(65536)
    # 剥离外壳打印的 PID 标记行
    m = re.search(rb'__PID__(\d+)\r?\n', bytes(stdoutBuf))
    pid = int(m.group(1)) if m else None
    if m:
        del stdoutBuf[m.start():m.end()]
    exitCode = channel.recv_exit_status() if channel.exit_status_ready() else None
    return {
        'exit': None if timedOut else exitCode,
        'out': bytes(stdoutBuf), 'err': bytes(stderrBuf),
        'timedOut': timedOut, 'reason': 'timeout' if timedOut else '',
        'pid': pid,
        'truncated': max(len(stdoutBuf), len(stderrBuf)) > MAX_OUTPUT_BYTES,
    }


@blueprint.route('/api/agent/hosts')
def agentHosts():
    agent, err = requireAgentScope()
    if agent is None:
        return err
    return jsonify({'hosts': _safeHosts(), 'tokenName': agent.get('name') or ''})


@blueprint.route('/api/agent/ssh/exec', methods=['POST'])
def agentExec():
    agent, err = requireAgentScope()
    if agent is None:
        return err
    data = request.get_json(silent=True) or {}
    node, nodeErr = nodeArg(data)
    if nodeErr is not None:
        return nodeErr
    from modules.agent_local import isLocalHost, localEnabled
    if isLocalHost(node):
        if not localEnabled():
            return jsonify({'error': '主机不存在'}), 404
        from modules.agent_local import agentLocalExec
        return agentLocalExec()
    rawCommand = data.get('command')
    command = str(rawCommand or '').strip()
    cwd = str(data.get('cwd') or '').strip()
    if not command:
        return jsonify({'error': '缺少 command'}), 400
    if isinstance(rawCommand, str) and '\x00' in rawCommand:
        return jsonify({'error': 'command 含 NUL 字符'}), 400
    if len(cwd) > 500:
        return jsonify({'error': 'cwd 过长'}), 400
    encoding = str(data.get('encoding') or 'text').lower()
    if encoding not in ('text', 'base64'):
        return jsonify({'error': 'encoding 只能是 text / base64'}), 400
    timeoutSec, timeoutErr = parseTimeoutSec(data)
    if timeoutErr:
        return jsonify({'error': timeoutErr}), 400

    hostEntry = resolveHost(node)
    if hostEntry is None:
        from modules.agent_federation import execViaMember
        return execViaMember(agent, node) or unknownHostError()
    hostName = hostEntry.get('name') or hostEntry.get('host') or ''

    started = time.monotonic()
    try:
        result = _execOnHost(hostEntry, command, timeoutSec, cwd)
    except paramiko.SSHException as e:
        auditAgentAction(agent, 'agent.exec', hostName, 'fail', command[:160])
        return jsonify({'error': 'SSH 执行失败: %s' % e}), 502
    durationMs = int((time.monotonic() - started) * 1000)

    auditAgentAction(agent, 'agent.exec', hostName,
                     result['reason'] or 'ok', command[:160])
    body = {'exit': result['exit'],
            'timedOut': result['timedOut'], 'reason': result['reason'],
            'outTruncated': result['truncated'],
            'durationMs': durationMs, 'timeoutSec': timeoutSec,
            'pid': result['pid'], 'node': hostName, 'host': hostName}
    if encoding == 'base64':
        body['outB64'] = base64.b64encode(result['out'][:MAX_OUTPUT_BYTES]).decode('ascii')
        body['errB64'] = base64.b64encode(result['err'][:MAX_OUTPUT_BYTES]).decode('ascii')
    else:
        body['out'] = result['out'][:MAX_OUTPUT_BYTES].decode('utf-8', 'replace')
        body['err'] = result['err'][:MAX_OUTPUT_BYTES].decode('utf-8', 'replace')
    return jsonify(body)


# ---------------------------------------------------------------- SFTP
# SFTP list/get/put 在 modules/agent_sftp.py（同蓝图, app.py 显式登记）。

# ---------------------------------------------------------------- 技能分发
# 技能清单/原文在 modules/agent_skills.py, 整包与包内文件在
# modules/agent_skill_files.py（同蓝图, app.py 显式登记）。
