# -*- coding: utf-8 -*-
"""长命令 exec job（Dot CLI 改进①）：稳定 job_id，断线/等待超时不丢结果。

端点（智能体令牌 full scope，与同步 exec 同档；路由挂 agent_api 蓝图）：
    POST /api/agent/exec/jobs                 创建（202）{node,command,cwd?,
                                               shell?,timeoutSec?,idempotencyKey?}
    GET  /api/agent/exec/jobs                 本令牌/主管的近期 job 列表
    GET  /api/agent/exec/jobs/<job_id>        状态（?wait=秒 长等到终态）
    GET  /api/agent/exec/jobs/<job_id>/logs   增量日志（offset/limit/tail）
    POST /api/agent/exec/jobs/<job_id>/cancel 取消（幂等）

状态机：queued → running → succeeded | failed | timed_out | cancelled |
error。字段分离（不许互相冒充）：exitCode 只在命令真跑完时有值（failed
带非零码）；timed_out 是命令被超时击杀（exitCode=null、timedOut=true）；
error 是传输/基础设施失败（error={code,message}，exitCode=null，另带
httpStatus 当失败来自 HTTP 层）；cancelled 是取消（exitCode=null）。
等待超时（status?wait= 到期 job 还在跑）不是失败：200 返回当前状态 +
waitTimedOut=true，job 继续跑，拿 job_id 随时回来查。

timeoutSec 1–86400（缺省 600）：异步 job 不占 HTTP 连接，长命令可超同步
exec 的 600 秒上限；联邦成员节点经成员同步 exec 转发，有效上限仍 600。
记录与日志落状态目录 exec_jobs/<job_id>.{json,out,err}（单流上限
2MiB，超限 truncated 标记并继续排空管道）；服务重启后未终态 job 标
error/interrupted（子进程已无法接管输出，不假装还在跑）。终态保留
7 天、总量上限 500，创建时 GC。idempotencyKey（同令牌/主管内）重试
创建返回原 job，不重复执行。访问控制：只有创建令牌（同名）或同主管
绑定的令牌可查/取消，输出可能含敏感内容不跨令牌开放。

取消语义：本机整树击杀（Windows taskkill /T、POSIX 进程组 TERM→KILL）、
SSH 远端进程组击杀（同同步 exec 超时路径）；联邦成员 job 标记 cancelled
后丢弃回程结果，成员侧命令可能跑到其自身超时为止（best-effort）。
scriptB64 暂不支持 job（显式 400，不静默降级），用同步 exec。
"""
import hashlib
import threading
import time
import uuid

from flask import current_app, g, jsonify, request

from modules import exec_job_runner as runner
from modules import exec_job_store as store
from modules import state_owner
from modules.agent_api import (auditAgentAction, blueprint, nodeArg,
                               requireAgentScope, resolveHost,
                               unknownHostError)
from modules.agent_local import resolveShell, isLocalHost, localEnabled
from modules.fsutil import decodeShellOut

TERMINAL = store.TERMINAL


def _getOwned(agent, jobId):
    root = store.root()
    rec = store.registry(root).get(str(jobId or ''))
    if rec is None or not store.JOB_ID_RE.match(str(jobId or '')):
        return root, None, (jsonify({'error': 'job 不存在: %s' % jobId,
                                     'code': 'job_not_found'}), 404)
    if not store.owned(agent, rec, str(getattr(g, 'agentLead', '') or '')):
        return root, None, (jsonify({'error': 'job 不属于当前令牌/主管',
                                     'code': 'job_forbidden'}), 403)
    return root, rec, None


def _parseTimeout(data):
    raw = data.get('timeoutSec')
    if raw is None or raw == '':
        return store.DEFAULT_TIMEOUT_SEC, None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None, 'timeoutSec 必须是 1–%d 的整数' % store.MAX_TIMEOUT_SEC
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, 'timeoutSec 必须是 1–%d 的整数' % store.MAX_TIMEOUT_SEC
    if isinstance(raw, float) and raw != value:
        return None, 'timeoutSec 必须是 1–%d 的整数' % store.MAX_TIMEOUT_SEC
    if value < 1 or value > store.MAX_TIMEOUT_SEC:
        return None, 'timeoutSec 超出范围（1–%d）' % store.MAX_TIMEOUT_SEC
    return value, None


def _memberNode(node):
    """联邦成员/复合节点判定（创建期校验，避免 job 跑起来才发现没这节点）。"""
    from modules.agent_federation import findMember
    from modules.task_node import federationNodeParts
    parts = federationNodeParts(node)
    if parts is not None:
        return bool(parts[0] and parts[1] and findMember(parts[0]))
    return findMember(node) is not None


@blueprint.route('/api/agent/exec/jobs', methods=['POST'])
def agentExecJobCreate():
    agent, err = requireAgentScope()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    if 'scriptB64' in data:
        return jsonify({'error': 'exec job 暂不支持 scriptB64，'
                                 '请用同步 /api/agent/ssh/exec 或 command',
                        'code': 'script_unsupported'}), 400
    node, nodeErr = nodeArg(data)
    if nodeErr is not None:
        return nodeErr
    rawCommand = data.get('command')
    command = str(rawCommand or '').strip()
    if not command:
        return jsonify({'error': '缺少 command'}), 400
    if isinstance(rawCommand, str) and '\x00' in rawCommand:
        return jsonify({'error': 'command 含 NUL 字符'}), 400
    cwd = str(data.get('cwd') or '').strip()
    if len(cwd) > 500:
        return jsonify({'error': 'cwd 过长'}), 400
    timeoutSec, timeoutErr = _parseTimeout(data)
    if timeoutErr:
        return jsonify({'error': timeoutErr}), 400
    local = isLocalHost(node)
    shell = str(data.get('shell') or '').strip().lower()
    hostEntry = None
    kind = 'local' if local else 'ssh'
    if local:
        if not localEnabled():
            return jsonify({'error': '主机不存在'}), 404
        shell, shellErr = resolveShell(data)
        if shellErr:
            return jsonify(shellErr), 400
    else:
        hostEntry = resolveHost(node)
        if hostEntry is None:
            if _memberNode(node):
                kind = 'federation'
            else:
                return unknownHostError()
    idem = str(data.get('idempotencyKey') or '').strip()
    if len(idem) > 128:
        return jsonify({'error': 'idempotencyKey 过长（≤128）'}), 400
    root = store.root()
    state_owner.ensureWritable('exec_jobs')
    reg = store.registry(root)
    owner = str(agent.get('name') or '')
    lead = str(agent.get('lead') or getattr(g, 'agentLead', '') or '')
    idemHash = hashlib.sha256(idem.encode()).hexdigest() if idem else ''
    with store.LOCK:
        store.gc(root, reg)
        if idemHash:
            for rec in reg.values():
                if rec.get('idempotencyKeyHash') == idemHash and (
                        rec.get('owner') == owner
                        or (lead and rec.get('lead') == lead)):
                    return jsonify(dict(store.public(rec), deduplicated=True)), 200
        rec = {'jobId': 'job_' + uuid.uuid4().hex[:16], 'status': 'queued',
               'node': node, 'cwd': cwd, 'shell': shell,
               'command': command[:500], 'createdAt': time.time(),
               'startedAt': None, 'finishedAt': None, 'durationMs': None,
               'timeoutSec': timeoutSec, 'exitCode': None, 'timedOut': False,
               'error': None, 'httpStatus': None, 'pid': None,
               'stdoutBytes': 0, 'stderrBytes': 0,
               'stdoutTruncated': False, 'stderrTruncated': False,
               'owner': owner, 'lead': lead,
               'idempotencyKeyHash': idemHash}
        reg[rec['jobId']] = rec
        store.persist(root, rec)
    token = (request.headers.get('X-Agent-Token')
             or request.headers.get('Authorization')
             or request.headers.get('X-Deskport-Token') or '')
    app = current_app._get_current_object()
    store.RUNTIME[rec['jobId']] = {'cancel': threading.Event(), 'root': root}
    threading.Thread(target=runner.run, daemon=True, name='exec-job-' + rec['jobId'],
                     args=(root, rec, kind, hostEntry, command, token,
                           app)).start()
    auditAgentAction(agent, 'agent.exec.job', node, 'created',
                     '%s %s' % (rec['jobId'], command[:120]))
    return jsonify(dict(store.public(rec), deduplicated=False)), 202


@blueprint.route('/api/agent/exec/jobs')
def agentExecJobList():
    agent, err = requireAgentScope()
    if err:
        return err
    try:
        limit = min(max(int(request.args.get('limit') or 50), 1), 200)
    except ValueError:
        limit = 50
    reg = store.registry(store.root())
    lead = str(getattr(g, 'agentLead', '') or '')
    rows = [r for r in reg.values() if store.owned(agent, r, lead)]
    rows.sort(key=lambda r: float(r.get('createdAt') or 0), reverse=True)
    return jsonify({'jobs': [store.public(r) for r in rows[:limit]],
                    'total': len(rows)})


@blueprint.route('/api/agent/exec/jobs/<job_id>')
def agentExecJobStatus(job_id):
    agent, err = requireAgentScope()
    if err:
        return err
    _rootDir, rec, errResp = _getOwned(agent, job_id)
    if errResp:
        return errResp
    from modules.task_wait import parseWaitSeconds
    waitSec = parseWaitSeconds(request.args.get('wait')) or 0
    deadline = time.monotonic() + waitSec
    while rec.get('status') not in TERMINAL and time.monotonic() < deadline:
        time.sleep(0.2)
    body = store.public(rec)
    body['waitTimedOut'] = bool(waitSec) and rec.get('status') not in TERMINAL
    return jsonify(body)


@blueprint.route('/api/agent/exec/jobs/<job_id>/logs')
def agentExecJobLogs(job_id):
    agent, err = requireAgentScope()
    if err:
        return err
    root, rec, errResp = _getOwned(agent, job_id)
    if errResp:
        return errResp

    def _intArg(name, default=0):
        try:
            return max(int(request.args.get(name) or default), 0)
        except ValueError:
            return default
    limit = min(max(_intArg('limit', 65536), 1), 1024 * 1024)
    tail = request.args.get('tail') in ('1', 'true')
    out = {'jobId': rec['jobId'], 'status': rec.get('status'),
           'exitCode': rec.get('exitCode'), 'error': rec.get('error'),
           'timedOut': bool(rec.get('timedOut'))}
    for stream, path in (('stdout', store.paths(root, rec['jobId'])[1]),
                         ('stderr', store.paths(root, rec['jobId'])[2])):
        size = int(rec.get(stream + 'Bytes') or 0)
        offset = _intArg(stream + 'Offset', _intArg('offset'))
        if tail:
            offset = max(0, size - limit)
        offset = min(offset, size)
        raw = b''
        try:
            with open(path, 'rb') as f:
                f.seek(offset)
                raw = f.read(limit)
        except OSError:
            raw = b''
        out[stream] = decodeShellOut(raw)
        out[stream + 'Offset'] = offset
        out['next' + stream.capitalize() + 'Offset'] = offset + len(raw)
        out[stream + 'Bytes'] = size
        out[stream + 'Truncated'] = bool(rec.get(stream + 'Truncated'))
    return jsonify(out)


@blueprint.route('/api/agent/exec/jobs/<job_id>/cancel', methods=['POST'])
def agentExecJobCancel(job_id):
    """取消（幂等）：已终态原样返回当前状态，不报错、不改写结果。"""
    agent, err = requireAgentScope()
    if err:
        return err
    root, rec, errResp = _getOwned(agent, job_id)
    if errResp:
        return errResp
    with store.LOCK:
        already = rec.get('status') in TERMINAL
        if not already:
            runtime = store.RUNTIME.get(rec['jobId']) or {}
            if runtime.get('cancel') is not None:
                runtime['cancel'].set()
            now = time.time()
            rec.update(status='cancelled', exitCode=None, error=None,
                       timedOut=False, finishedAt=now,
                       durationMs=int((now - float(rec.get('startedAt')
                                                    or rec.get('createdAt')
                                                    or now)) * 1000))
            store.persist(root, rec)
    if not already:
        auditAgentAction(agent, 'agent.exec.job', rec.get('node'),
                         'cancelled', rec['jobId'])
    return jsonify(dict(store.public(rec), alreadyTerminal=already))


