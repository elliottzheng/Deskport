# -*- coding: utf-8 -*-
"""任务路由层：/api/tasks 参数校验、调用 store/runner、返回 JSON 或文件。"""
import datetime
import io
import json
import logging
import os
import re
import shutil
import time
import uuid
from functools import wraps
from flask import (Blueprint, Response, g, jsonify, request, send_file,
                   stream_with_context)
import config
from modules.kimi_acp import KimiAcp
from modules import kimi_acp
from modules import task_activity, task_admission, task_create_lock, task_events
from modules import task_effort, task_policy
from modules import task_result, task_result_mcp
from modules import tasks_runner as runner
from modules import task_state, task_steer, task_title
from modules import tasks_store as store
from modules import worklines_store
from modules import fsutil, node_path, staging, task_cwd, task_node
from modules import agent_nodes
from modules import leads_inbox, leads_store
from modules import model_availability
from modules import events
from modules import task_inputs
from modules import session_adopt, task_drain
from modules.task_wait import (_blockWait, _parseWaitSeconds, _waitSnapshot,
                               parseWaitSeconds)
blueprint = Blueprint('tasks', __name__)
log = logging.getLogger('tasks')
def taskRoute(fn):
    """统一「加载任务 → 404 → 注入 task」，路由体只留业务。"""
    @wraps(fn)
    def wrapper(taskId, *args, **kwargs):
        store.repo.load()
        task = store.repo.get(taskId)
        if not task:
            return jsonify({'error': '任务不存在'}), 404
        return fn(task, taskId, *args, **kwargs)
    return wrapper

def _agentOnBehalfOf():
    """on_behalf_of：令牌代表谁；没有就不传（events.log 缺省空串）。"""
    who = str(getattr(g, 'agentOnBehalfOf', '') or '').strip()
    return {'on_behalf_of': who} if who else {}


def _remoteAddr():
    """后台线程（批次 G2 流水线）没有请求上下文 → 返回 ''，审计不炸主链路。"""
    try:
        return request.remote_addr or ''
    except RuntimeError:
        return ''

@blueprint.route('/api/tasks', methods=['GET'])
def listTasks():
    from modules import task_archive_api
    payload, code = task_archive_api.buildTaskListResponse(
        request.args, getattr(g, 'agentLead', ''), _nodeLoads, runner.maxRunning)
    return jsonify(payload), code


def _nodeLoads(items):
    """各执行点当前 running 数与生效上限（批次 P）：覆盖已声明 + 有任务的执行点。"""
    running, seen = {}, []
    for t in items:
        name = task_node.normalize(t.get('node'))
        if name not in seen:
            seen.append(name)
        if t.get('status') == 'running':
            running[name] = running.get(name, 0) + 1
    names = agent_nodes.knownNodeNames()
    local = config.getLocalAgentNode()
    names.append(local['name'] if local is not None else task_node.LOCAL)
    names += [m['name'] for m in config.getRemotes()]
    names += [n for n in seen if n not in names]
    return [{'name': n, 'running': running.get(n, 0), 'limit': runner.limitFor(n)} for n in names]


def _mergeWorklineDefaults(data, wl):
    """工作线给的默认执行点/目录/模型/模式/边界；请求里显式给的优先。

    旧工作线的字段映射在 task_node 里做一次；旧远端线缺 node 直接报错让人补，
    不能悄悄落到本机。返回 (data, errorPayload)，无错时 errorPayload 为 None。
    """
    data = dict(data)
    wlNode, missing = task_node.worklineNode(wl)
    if not str(data.get('node') or '').strip():
        data['node'] = wlNode
        if missing:
            return data, {'error': '工作线 %s 记录的是旧版远端执行点但缺少 node，'
                                   '请先 PUT /api/worklines/%s 补 node'
                                   % ((wl.get('id') or ''), (wl.get('id') or ''))}
    if not data.get('cwd') and wl.get('cwd'):
        data['cwd'] = wl['cwd']
    defaults = wl.get('defaults') or {}
    for key in ('model', 'mode'):
        if not data.get(key) and defaults.get(key):
            data[key] = defaults[key]
    if not data.get('policy') and wl.get('policy'):
        data['policy'] = wl['policy']
    return data, None


@blueprint.route('/api/tasks', methods=['POST'])
def createTask():
    data = request.get_json(force=True, silent=True) or {}
    payload, code = createTaskResponse(data)
    return jsonify(payload), code

def createTaskResponse(data, start=True, requested_task_id=''):
    if not (requested_task_id
            and re.fullmatch(r'[0-9a-f]{12}', requested_task_id)):
        return _createTaskResponseInner(data, start, '')
    with task_create_lock.serialized(requested_task_id):
        return _createTaskResponseInner(data, start, requested_task_id)

def _createTaskResponseInner(data, start=True, requested_task_id=''):
    """建任务核心（/api/tasks 与 /api/worklines/<id> 的派活共用）。

    返回 (payload, status)。工作线（R5-1a）在这里合并默认值、注入接力棒。
    start=False（批次 A：一键托管主管用）：只建卡不启动会话——调用方先把
    技能包与令牌落盘再 startTask，避免会话首轮跑时文件还没就位；失败回滚
    也因此不需要杀会话（从没起过）。
    """
    store.repo.load()
    data = dict(data or {})
    # 联邦离线入队预分配 id (Dot WS-1): 仅内部调用方传参, 公开 API
    # body 里的同名字段不认; 已存在 = at-least-once 重发, 幂等回原卡。
    if requested_task_id and re.fullmatch(r'[0-9a-f]{12}', requested_task_id):
        existing = store.repo.get(requested_task_id)
        if existing is not None:
            return ({'task': store.repo.summary(existing), 'paths': [],
                     'idempotent': True}), 202
    else:
        requested_task_id = ''
    # 批次 Q：令牌绑了主管时，建任务自动记归属（task.lead）。主管停用或
    # 记录缺失（悬空绑定）只拦建任务——对已有任务的读/等/续聊/审批/关闭
    # 照常（规格 Q5），所以闸门放在这里而不是任务路由上。
    leadId = str(getattr(g, 'agentLead', '') or '')
    if leadId:
        lead = leads_store.get(leadId)
        if lead is None or (lead.get('status') or '') != 'active':
            label = (lead or {}).get('name') or leadId
            why = ('不存在（令牌绑定的主管记录缺失）' if lead is None
                   else '已停用（%s）' % (lead.get('status') or ''))
            return ({'error': '主管 %s %s，不能再派活' % (label, why),
                     'lead': leadId,
                     'status': (lead or {}).get('status') or ''}), 403
    if (legacy := task_node.rejectLegacyEngine(data)):
        return {'error': legacy}, 400
    worklineId = str(data.get('workline') or data.get('worklineId') or '').strip()
    workline = None
    if worklineId:
        workline = worklines_store.repo.get(worklineId)
        if workline is None:
            return {'error': '工作线不存在: %s' % worklineId}, 404
        data, wlError = _mergeWorklineDefaults(data, workline)
        if wlError:
            return wlError, 400
    prompt = (data.get('prompt') or '').strip()
    paths = data.get('paths') or []
    if not prompt:
        return ({'error': '任务描述不能为空'}), 400
    if len(prompt) > 4000:
        return ({'error': '任务描述过长（上限 4000 字符）——大文件请先'
                                 '上传到本机再用 paths 引用'}), 400
    if not isinstance(paths, list) or len(paths) > 20:
        return ({'error': 'paths 必须是数组且不超过 20 项'}), 400
    node = task_node.normalize(data.get('node'))
    local = task_node.isLocal(node)
    if task_node.isFederationNode(node):
        from modules.tasks_federation import resolveFederationNode
        member, info, error, code = resolveFederationNode(node)
        if error:
            return error, 400 if code == 404 else code
        node = task_node.federationNodeName(member['name'], info['name'])
        agent_nodes.cacheNodeInfo(node, info)
    from modules import task_policy_preset
    mode = (data.get('mode') or task_policy_preset.defaultMode(
        project_id=str(data.get('projectId') or ''), cwd=str(data.get('cwd') or ''))).lower()
    if mode not in ('auto', 'default', 'plan', 'yolo'):
        return ({'error': 'mode 只能是 auto / default / plan / yolo'}), 400
    model = str(data.get('model') or '').strip()
    if model:
        if len(model) > 100 or any(c < ' ' for c in model):
            return ({'error': 'model 不合法（≤100 字符，无控制字符）'}), 400
    # 批次 G1：结构化结果要求（可选）——建卡时定，提交时按它校验（详见
    # modules/task_result.py；技能包 --expects 同一取值）
    expects, expErr = task_result.normalizeExpects(data.get('expects'))
    if expErr:
        return ({'error': expErr}), 400
    taskCwd = remoteCwd = ''
    cwdSource = 'workspace'
    try:
        policy = task_policy.validatePolicy(data.get('policy'))
        if local:
            taskCwd = task_cwd.resolve(data.get('cwd'))
            if data.get('cwd'):
                cwdSource = 'explicit'
    except ValueError as e:
        return ({'error': str(e)}), 400
    # P0-1（外部智能体反馈 2026-11-14，已实测复现）：mode=auto/yolo 时 hub 让
    # 节点侧 kimi 自行批准一切（session/set_mode），policy 漏斗收不到调用——
    # denyCommands 被静默作废，"外推前停下来审批"的承诺落空。显式拒绝这对组合。
    if mode in ('auto', 'yolo') and (policy.get('denyCommands') or []):
        return ({'error': 'mode=%s 与 denyCommands 矛盾：该模式下执行方自行批准'
                          '所有调用，denyCommands 不会生效（已复现：echo 直接被'
                          '放行）。要强制人工审批请用 mode=default；要全自动就'
                          '不要配 denyCommands' % mode}), 400
    if not local:
        if not task_node.isFederationNode(node) \
                and agent_nodes.findNode(node) is None \
                and agent_nodes.findFederationMember(node) is None:
            return ({'error': '执行点不存在（agent node 或联邦成员）',
                            'nodes': agent_nodes.listNodeNames()}), 400
        remoteCwd = str(data.get('cwd') or '').strip()
        cwdSource = 'explicit' if remoteCwd else ''
        if not remoteCwd:
            remoteCwd = node_path.nodeDefaultCwd(node)
            cwdSource = 'node-default' if remoteCwd else ''
        if not remoteCwd:
            return ({'error': '执行点 %s 需要 cwd（该机器上的工作目录）' % node,
                            'hint': 'cwd 必须是执行点上已存在的目录（由执行点校验）'}), 400
        if len(remoteCwd) > 500:
            return ({'error': 'cwd 过长'}), 400
        # 批次 NODE-OS：按执行点自报平台前置校验 cwd 语法——Windows 执行点
        # 收到 /tmp 时 Popen(cwd=...) 抛的 FileNotFoundError 会被对端归成
        # 「找不到 kimi 命令」，根因就在这；os 未知（老 node/老成员）不校验
        cwdErr = node_path.cwdError(node, remoteCwd)
        if cwdErr:
            return ({'error': cwdErr}), 400
        # 批次 B3：cwd 还必须落在执行点自报的允许根之下（cwdRoots 非空才
        # 校验；空 = 未知，沿用只查语法）。原来远端 cwd 能指到对端任何可写
        # 目录，附件也会落进 <cwd>/.deskport-inputs/<taskId>/——先拦在建卡前
        rootsErr = node_path.cwdRootsError(node, remoteCwd)
        if rootsErr:
            return ({'error': rootsErr}), 400
        # R5-1a：联邦执行点的首条消息受对端 4000 上限约束，接力棒无法保证
        # 到达；先明确拒绝，别让工作线悄悄丢棒（R5-1b 再补）
        if workline and (task_node.isFederationNode(node)
                         or agent_nodes.findFederationMember(node) is not None):
            return ({'error': '工作线暂不支持联邦执行点（R5-1b 再做），'
                              '请改用 agent node'}), 400
        # 非本机的 paths/attachments 不丢弃：下面经 task_inputs 投到执行点机器
    policy = task_policy_preset.resolvePolicy(
        policy, mode, cwd=taskCwd or remoteCwd,
        project_id=str(data.get('projectId') or ''),
        preset_name=data.get('policyPreset'))
    # 接手已有 Kimi CLI 会话（第二轮反馈 §2）：默认先 fork 复制一次（只首次），
    # 避免与用户开着的终端并发写；fork:false 未被占用才直接接管；续接按 sessionId load
    kimiSessionId = str(data.get('kimiSessionId') or '').strip()   # 用户传的原会话
    kimiSessionFork = False
    loadedSessionId = ''                                           # 实际加载的会话
    if kimiSessionId:
        if not re.match(r'^session_[0-9a-f-]{36}$', kimiSessionId):
            return ({'error': 'kimiSessionId 格式不合法（应为 session_<uuid>，'
                            'GET /api/tasks/kimi-sessions 可列出候选）'}), 400
        fork = data.get('fork', True)
        if isinstance(fork, str):
            fork = fork.strip().lower() != 'false'
        kimiSessionFork = bool(fork)
        if local:
            loadedSessionId = kimiSessionId
            if fork:
                try:
                    loadedSessionId = kimi_acp.forkSession(kimiSessionId)
                except RuntimeError as e:
                    return ({'error': str(e),
                                    'hint': '会话可能正被占用（先关掉那个终端）或不存在'}), 400
            else:
                store.repo.load()
                with store.repo.lock:
                    live = [t for t in store.repo.list()
                            if t.get('sessionId') == loadedSessionId
                            and t.get('status') in ('queued', 'running', 'waiting')]
                if live:
                    return ({'error': '该会话已被任务 %s 接管，不能再次直接接管'
                                    % live[0]['id'],
                                    'hint': '去掉 fork:false 改用 fork 副本'}), 409
        # 非本机：kimiSessionId/fork 原样透传到执行点侧 fork+load（R4-7）
        elif not kimiSessionFork:
            # 批次 DR：直接接管撞上未关闭任务 → 409 点名（与本机分支同义），
            # 不抢活会话；fork 副本的占用由接回重试链路兜（session_adopt）
            holders = session_adopt.holdersOf(kimiSessionId)
            if holders:
                return ({'error': '该会话正被未关闭任务占用，不能直接接管',
                         'holders': holders,
                         'hint': '先关闭占用任务，或改用 fork 副本接手'}), 409
    # 模型白名单：执行点声明了可选列表时必须命中（§7.1 按活的性质挑模型）
    decl = agent_nodes.nodeModelDecl(node)
    if model and decl['models'] and model not in decl['models']:
        return ({'error': '执行点 %s 不支持模型 %s' % (decl['name'], model),
                        'models': decl['models'],
                        'defaultModel': decl['default']}), 400
    # R4-10 模型可用性门禁：24h 内探测失败的直接拒绝，省一次必然失败的派活；
    # 没探测过的（usable=null）照常放行
    gateErr, gateAvail = model_availability.modelGate(node, model)
    if gateErr:
        return ({'error': gateErr,
                        'usableModels': gateAvail['usableModels'],
                        'model': model,
                        'probedModelStatus': (gateAvail['modelStatus'].get(model))}), 400
    # 实际生效的模型：用户没传就落执行点默认（可追溯"这个结论是哪个模型给的"）
    modelEffective = model or decl['default']
    effort, effortErr = task_effort.normalize(data.get('effort'))
    if effortErr:
        return ({'error': effortErr}), 400
    if effort:
        effortErr, effortOptions = task_effort.validate(node, modelEffective, effort)
        if effortErr:
            return ({'error': effortErr, 'efforts': effortOptions}), 400
    with store.repo.lock:
        limit = runner.limitFor(node)
        running = [t for t in store.repo.list() if t.get('status') == 'running'
                   and task_node.normalize(t.get('node')) == node]
        # 建卡准入（M5 内存水位 + R4-9/批次 P 并发上限）在 task_admission
        gate = task_admission.admission(node, limit, running, mode)
        if gate:
            return gate, 429
        taskId = requested_task_id or uuid.uuid4().hex[:12]
        workspace = os.path.join(store.taskRoot(),
                                 datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
                                 + '-' + store._slug(prompt) + '-' + taskId[:4])
    # 复制/投递可能很慢，不能持有全局锁——否则列表/事件轮询全被阻塞
    attachments = data.get('attachments') or []
    if not isinstance(attachments, list) or len(attachments) > 20:
        return ({'error': 'attachments 必须是数组且不超过 20 项'}), 400
    inputs = list(paths)          # 实际给执行方的输入（远端 = 投递后的绝对路径）
    try:
        os.makedirs(workspace, exist_ok=False)
        if local:
            manifest = store._collectSources(paths, workspace)
            manifest += store._saveAttachments(attachments, workspace)
        else:
            manifest = []
            if inputs or attachments:
                note = '附件已投递到 %s' % task_inputs.dirFor(
                    node, remoteCwd, taskId)
                if len(prompt) + 1 + len(note) > 4000:
                    raise task_inputs.DeliverError(
                        '任务描述加上附件位置后超过 4000 字符', 400)
                delivered = task_inputs.deliver(node, remoteCwd, taskId,
                                                inputs, attachments)
                inputs = delivered['paths']
                prompt = prompt + '\n' + note
    except task_inputs.DeliverError as e:
        shutil.rmtree(workspace, ignore_errors=True)
        return ({'error': str(e)}), e.status
    except (OSError, ValueError, shutil.Error) as e:
        try:
            shutil.rmtree(workspace, ignore_errors=True)
        except OSError:
            pass
        return ({'error': str(e)}), 400
    # 批次 T：显式标题（可选，1–40 字超长截断）；没给按提示词推默认标题，
    # 带工作线时套「工作线标题 · 默认标题」——titleSource 记来历，老任务
    # （无该键）在摘要输出时按同规则补推（tasks_store.titleFor）
    if (rawTitle := data.get('title')) is not None \
            and not isinstance(rawTitle, str):
        return ({'error': 'title 需为字符串（1–40 字；留空自动生成）'}), 400
    title, titleSource = task_title.resolveTitle(rawTitle, prompt, workline)
    task = {
        'id': taskId, 'title': title, 'titleSource': titleSource,
        'prompt': prompt, 'workspace': workspace, 'status': 'queued',
        'createdAt': store._now(), 'startedAt': 0, 'endedAt': 0,
        'seq': 0, 'events': [], 'lastText': '',
        'resultFiles': [], 'error': '', 'sessionId': loadedSessionId,
        'kimiSessionId': kimiSessionId,
        'kimiSessionFork': kimiSessionFork,
        'owner': getattr(g, 'agentTokenName', '') or '面板',
        # 批次 Q：派活的主管（令牌绑定）；没绑为 ''，老任务加载时也没有这个键
        'lead': leadId,
        'mode': mode, 'model': model, 'modelEffective': modelEffective,
        'effort': effort,
        'policy': policy,
        'resume': False, 'closedByUser': False,
        'pendingPermission': '', 'lastActiveAt': 0,
        'node': node,
        'cwd': (taskCwd or workspace) if local else remoteCwd,
        'cwdSource': cwdSource,
        'sources': manifest,
        # 批次 G1：结构化结果要求（'' = 不要求；提交面见 task_result_api/mcp）
        'expects': expects,
        # 批次 G2：所属工作项（平台流水线建的任务带它；'' = 普通任务）
        'workItemId': str(data.get('workItemId') or '').strip(),
    }
    injected = ''
    if workline:
        # 接力棒注入（R5-1a）：预算按"首条消息总长 ≤ PROMPT_LIMIT"算，
        # 正文放不下就降级成摘要 + 指路工作区的 WORKLINE.md
        doc = worklines_store.repo.readDoc(workline)
        base = store._promptFor(task, manifest)
        _block, injected = worklines_store.attach(task, workline, doc, len(base))
    with store.repo.lock:
        store.repo.put(task)
        store.repo.save()
    store.repo.append_event(task, 'status', text='任务已创建',
                            cwd=task['cwd'], cwdSource=cwdSource)
    if workline:
        store.repo.append_event(task, 'status',
                                text='工作线 %s（%s）接力棒已注入 rev %s（%s）'
                                % (workline['id'], workline.get('title') or '',
                                   (workline.get('rev') or '')[:8], injected))
    tokenName = getattr(g, 'agentTokenName', '')
    if tokenName:
        # 外部智能体经令牌通道建任务: 写系统审计（任务卡事件之外独立留痕）
        detail = prompt[:160] + (' · model=%s' % model if model else '')
        events.log('agent.task.create', tokenName, 'ok', detail,
                   _remoteAddr(), **_agentOnBehalfOf())
    if start:
        runner._startTask(task, manifest)
    waitSec = _parseWaitSeconds(data.get('wait'))
    if waitSec:
        # 发完直接阻塞到回合结束/需决策（R4-3），省一次轮询往返；
        # task: summaryBrief 让调用方不重查任务卡就能拿到元数据
        snap = _blockWait(task, 0, waitSec)
        snap['task'] = store.repo.summaryBrief(task)
        snap['titleSource'] = task.get('titleSource') or ''
        snap['paths'] = inputs
        return (snap), 200
    return ({'task': store.repo.summary(task), 'paths': inputs,
             'titleSource': task.get('titleSource') or ''}), 202


def startTask(task, manifest):
    """启动任务会话（批次 A：一键托管主管把「建卡」与「启动」分两步用）。

    建卡（createTaskResponse(start=False)）之后、技能包/令牌落盘之后调用；
    其余调用方走 createTaskResponse 的默认路径，不经过这里。
    """
    runner._startTask(task, manifest)


@blueprint.route('/api/tasks/<taskId>', methods=['GET'])
@taskRoute
def getTask(task, taskId):
    out = store.repo.summary(task)
    out['sources'] = task.get('sources', [])
    # 批次 G1：最新结构化结果（精简版）与提交次数（完整历史在事件流）
    out['result'], out['resultCount'] = task_result.latestFor(task)
    # R4-8：执行方状态可观测
    usage = task.get('usage') or {}
    if usage.get('used') is not None:
        out['context'] = {'used': usage.get('used'), 'max': usage.get('size')}
    out['commands'] = task.get('commands') or []
    out['lastSeq'] = task.get('seq', 0)
    # M2/M4/M5 可观测字段（当前工具/排队/后台进程/可用内存），构造在 task_activity
    out.update(task_activity.cardExtras(task))
    if request.args.get('events') == '1':
        # 默认不带 events（调用方字节预算）；增量订阅走 /events 端点，
        # ?events=1 保留旧行为供一次性全量对账
        out['events'] = task.get('events', [])[-500:]
    return jsonify({'task': out})


def _waitTimeoutSec(value):
    """/wait 的 timeout 解析：缺省/非数字 300；0/负数等 1 秒。

    与 wait 字段（0/非数字 = 不等待，P3b）刻意不同：timeout 的对外契约自
    R4 起就是「0/负数 → max(1, …) 等 1s」，调用方拿 timeout=0 当快速探针；
    parseWaitSeconds 把 0/负数归并成 None 后，这里显式补回老行为——否则
    `or 300` 会把探针变成挂住 5 分钟（P3b 退回整改实测复现）。
    """
    secs = parseWaitSeconds(value)
    if secs:
        return secs
    try:
        return 1 if int(value) <= 0 else 300
    except (TypeError, ValueError):
        return 300


@blueprint.route('/api/tasks/<taskId>/wait')
@taskRoute
def taskWait(task, taskId):
    try:
        after = int(request.args.get('after') or 0)
    except ValueError:
        after = 0
    timeout = _waitTimeoutSec(request.args.get('timeout'))
    return jsonify(_blockWait(task, after, timeout))


@blueprint.route('/api/tasks/<taskId>/events')
@taskRoute
def taskEvents(task, taskId):
    # after 与 since 等价接受（外部反馈：手册写 since 实现是 after，别为难调用方）
    after = request.args.get('after') or request.args.get('since') or 0
    try:
        after = int(after)
    except ValueError:
        after = 0
    events = [e for e in task.get('events', []) if e.get('seq', 0) > after]
    # R4-0：types=逗号分隔过滤；maxText=n 把 text 截到 n 字并带
    # truncated/textLen——大字段按需取，缺省行为不变
    typesArg = request.args.get('types') or ''
    if typesArg.strip():
        wanted = {t.strip() for t in typesArg.split(',') if t.strip()}
        events = [e for e in events if e.get('type') in wanted]
    maxTextArg = request.args.get('maxText')
    if maxTextArg is not None:
        try:
            maxText = int(maxTextArg)
        except ValueError:
            return jsonify({'error': 'maxText 必须是非负整数'}), 400
        if maxText < 0:
            return jsonify({'error': 'maxText 必须是非负整数'}), 400
        trimmed = []
        for e in events:
            text = e.get('text')
            if isinstance(text, str) and len(text) > maxText:
                e = dict(e)
                e['text'] = text[:maxText]
                e['truncated'] = True
                e['textLen'] = len(text)
            trimmed.append(e)
        events = trimmed
    return jsonify({'status': task.get('status'), 'events': events,
                    'lastText': task.get('lastText', ''),
                    'resultFiles': task.get('resultFiles', []),
                    # 批次 G1：最新结构化结果随事件轮询带回（结果卡片实时刷新）
                    'result': task.get('result') or None,
                    'resultCount': int(task.get('resultCount') or 0),
                    'error': task.get('error', ''),
                    'queuedMessages': len(task.get('messageQueue') or []),
                    'pendingPermission': task.get('pendingPermission') or '',
                    'canContinue': (task.get('status') in ('waiting', 'paused')
                                    and bool(task.get('sessionId'))),
                    'canResume': (task.get('status') in ('failed', 'interrupted')
                                  and bool(task.get('sessionId'))),
                    'awaitingAnswer': bool(task.get('awaitingAnswer')),
                    'mode': task.get('mode') or 'auto'})


@blueprint.route('/api/tasks/<taskId>/events/<int:seq>/redact',
                 methods=['POST'])
@taskRoute
def taskEventRedact(task, taskId, seq):
    """处理端清除一条事件的内容（反馈 f10b6e05 的事后补救）。

    只归处理者：网页会话。智能体令牌 403——执行方不能抹自己的日志。
    密钥泄进流里后写时脱敏已来不及，这条给主管/用户一个「清除这条」的口子；
    jsonl 落 event_redact 补丁（只追加），重启回填与按 seq 读取照旧生效。
    """
    if str(getattr(g, 'agentTokenName', '') or ''):
        return jsonify({'error': '清除事件内容只归处理者（网页会话）'}), 403
    ok, why = store.repo.redactEvent(task, seq, by='面板')
    if not ok:
        return jsonify({'error': why}), 400
    events.log('task.event.redact', taskId, 'ok', 'seq=%s' % seq,
               request.remote_addr or '')
    return jsonify({'ok': True, 'seq': seq,
                    'text': task_events.REDACTED_TEXT})


@blueprint.route('/api/tasks/<taskId>/events/stream')
@taskRoute
def taskEventStream(task, taskId):
    """SSE：任务事件推送（cookie 与令牌均可）。

    轮询端点保留不变；本端点面向外部智能体的实时观察——
    事件到达即推，18s 心跳，closed/cancelled 后发 end 关流。
    """
    since = 0
    try:
        since = int(request.args.get('since') or 0)
    except ValueError:
        pass

    def gen():
        nonlocal since
        heartbeat = time.monotonic()
        try:
            while True:
                with store.repo.lock:
                    events = list(task.get('events') or [])
                    status = task.get('status') or ''
                for event in events:
                    if event.get('seq', 0) <= since:
                        continue
                    since = max(since, event.get('seq', 0))
                    yield 'data: %s\n\n' % json.dumps(event, ensure_ascii=False)
                if status in ('closed', 'cancelled'):
                    yield 'event: end\n\n'
                    return
                now = time.monotonic()
                if now - heartbeat >= 18:
                    yield ': keepalive\n\n'
                    heartbeat = now
                time.sleep(0.6)
        except GeneratorExit:
            return

    resp = Response(stream_with_context(gen()),
                    mimetype='text/event-stream; charset=utf-8')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@blueprint.route('/api/tasks/<taskId>/cancel', methods=['POST'])
@taskRoute
def cancelTask(task, taskId):
    if task.get('status') not in ('queued', 'running'):
        return jsonify({'ok': True, 'status': task.get('status')})
    with store.repo.lock:
        client = store.repo.runningClient(taskId)
        agent = store.repo.agentOf(taskId)
    if isinstance(client, KimiAcp):
        runner._denyPendingPermission(agent)
        try:
            client.cancel()
        except Exception:
            pass
        store.repo.append_event(task, 'status', text='已请求停止当前这轮')
        return jsonify({'ok': True, 'status': task.get('status')})
    if client is not None:
        # R4-5/缺陷修复：cancel 只结束当前这一轮（node/联邦执行点与 stdio 同
        # 语义）——轮结束后 runner 把任务置回 waiting，任务保持可续聊；
        # 不再终态化成 cancelled（那会让后续 message 一律 409）
        runner._denyPendingPermission(agent)
        nodeStillRunning = False
        try:
            # L4：RemoteAcpClient.cancel 发完 session/cancel 后读一次节点
            # 实况（既有 GET /api/sessions/<sid>，节点协议不改）——回合还在
            # 跑就如实说 nodeStillRunning，不假装停了
            nodeStillRunning = bool(client.cancel())
        except Exception:
            pass
        store.repo.append_event(task, 'status', text='已请求停止当前这轮')
        payload = {'ok': True, 'status': task.get('status')}
        if nodeStillRunning:
            payload['nodeStillRunning'] = True
        return jsonify(payload)
    # 没有活客户端（web 重启后的残留 running 等）：无法只停这一轮，保留终态取消
    task_state.transition(task, task_state.TaskState.CANCELLED)
    task['endedAt'] = store._now()
    store.repo.append_event(task, 'status', text='任务已取消')
    return jsonify({'ok': True, 'status': task.get('status')})


@blueprint.route('/api/tasks/<taskId>/message', methods=['POST'])
@taskRoute
def taskMessage(task, taskId):
    data = request.get_json(force=True, silent=True) or {}
    text = (data.get('text') or '').strip()
    if not text:
        return jsonify({'error': '消息不能为空'}), 400
    if len(text) > 8000:
        return jsonify({'error': '消息过长'}), 400
    mode = (data.get('mode') or 'queue').lower()
    if mode not in ('queue', 'steer', 'reject'):
        return jsonify({'error': 'mode 只能是 queue / steer / reject'}), 400
    payload, code = deliverMessage(task, text, mode,
                                   _parseWaitSeconds(data.get('wait')), steer=data.get('steer') is True)
    return jsonify(payload), code


def deliverMessage(task, text, mode='queue', waitSec=None, by='', steer=False):
    """投递一条消息到任务（/message 与工作线自动路由共用）。

    R5-5 轮中插话：queue（默认）= 本轮结束后自动投递（服务端持久化，web
    重启不丢）；steer = 插队首并打断当前轮（stopReason=cancelled 落卡后
    立即投递）；reject = 保留旧行为（轮中 409）。mode 只在会 409 的场景
    生效：waiting 直接投、paused 走续聊唤醒，均不受影响。
    steer=True（M3，与 mode 独立）：running 中不打断地注入当前轮；ACP 无轮
    中注入通道，执行端不支持时如实 409；未在运行时照常立即投递（参数无效）。
    by（补 4）：发信人记名（sweeper 传 '收件箱'，不落"面板"）；缺省空 = 现有行为。返回 (payload, status)。
    """
    taskId = task.get('id') or ''
    status = task.get('status')
    with store.repo.lock:
        if task.get('autoArchiveWarnedAt'):
            task['autoArchiveWarnedAt'] = 0
        agent = store.repo.agentOf(taskId)
    # live 挂起审批：reject 保持 409 带 pending（R4-3c #3 原行为）；
    # queue/steer 照常入队——投递时机由 runner 的审批闸门兜住（审批不落定
    # 不投，否则旧审批 5 分钟超时拒绝会把刚开的新一轮带死，R4-3c #3）
    pending = _waitSnapshot(task, task.get('seq', 0) or 0).get('pending')
    if pending and mode == 'reject':
        return ({'error': '有等待处理的审批（可能是上一轮的后台调用），'
                           '先通过 /permission 批准或拒绝，再续聊',
                 'pending': pending}), 409
    if agent:
        if status == 'running':
            if steer:
                return task_steer.handle(task, text, by, agent)
            if mode == 'reject':
                return ({'error': '这一轮还在执行，等结束或先点停止'}), 409
            steer = mode == 'steer'
            item, pos = _enqueueMessage(task, text, steer, by=by)
            if steer:
                # 插话语义：打断当前轮，队首消息在轮停止后立即投递。
                # 与 /cancel 同链路：先拒掉挂起审批再 cancel，防止旧审批
                # 超时拒绝殃及下一轮
                runner._denyPendingPermission(agent)
                client = agent.get('client')
                if client is not None:
                    try:
                        client.cancel()
                    except Exception:
                        pass
                store.repo.append_event(task, 'status',
                             text='主控插话，正在打断当前轮（队首投递）')
            else:
                store.repo.append_event(task, 'status',
                             text='消息已排队（第 %d 位，本轮结束后投递）' % pos)
            # 唤醒信号：轮中时轮结束被消费，与轮结束竞态（恰好已 waiting）
            # 时立即唤醒清队——多余信号无害
            agent['queue'].put({'type': 'drain'})
            return ({'queued': True, 'position': pos, 'steered': steer,
                     'messageId': item.get('id') or ''}), 202
        if status not in ('waiting',):
            return ({'error': '会话当前状态不能继续: %s' % status}), 409
        if pending:
            # waiting 但有轮间挂起审批（后台调用残响，R4-3c）：入持久化队列，
            # 审批落定后由 runner 的唤醒信号投递（闸门见 _popQueuedMessage）
            item, pos = _enqueueMessage(task, text, by=by)
            store.repo.append_event(task, 'status',
                         text='消息已排队（等审批落定后投递，第 %d 位）' % pos)
            agent['queue'].put({'type': 'drain'})
            return ({'queued': True, 'position': pos, 'steered': False,
                     'messageId': item.get('id') or ''}), 202
        if task_drain.draining():
            # 排空期间（部署中，批次 DR）：等待中的会话只收消息、不开新一轮；
            # 排空结束后由唤醒信号自动投递（消息在持久队列里，重启不丢）
            item, pos = _enqueueMessage(task, text, by=by)
            store.repo.append_event(task, 'status',
                         text='部署排空中，消息已排队（第 %d 位，排空结束后自动投递）' % pos)
            return ({'queued': True, 'position': pos, 'steered': False,
                     'draining': True, 'messageId': item.get('id') or ''}), 202
        # 本地状态 waiting 不代表节点真的空闲：幽灵回合/迟到 turn_end 会让
        # hub 提前收轮（反馈 deb5de03）。直 wake 前先问节点实况；True 或
        # 查询失败（None）都走持久队列 + drain，runner 的撞忙等待会等旧
        # 回合结束再投，绝不另起回合。
        strict = getattr(agent.get('client'), 'sessionRunningStrict', None)
        if strict is not None and strict() is not False:
            item, pos = _enqueueMessage(task, text, by=by)
            store.repo.append_event(task, 'status',
                         text='节点回合仍在跑，消息已排队（第 %d 位，本轮结束后投递）' % pos)
            agent['queue'].put({'type': 'drain'})
            return ({'queued': True, 'position': pos, 'steered': False,
                     'messageId': item.get('id') or ''}), 202
        wake = {'type': 'message', 'text': text}
        if by:
            wake['by'] = by       # 补 4：runner 落 user 事件时记发信人
        agent['queue'].put(wake)
        with store.repo.lock:
            task_state.transition(task, task_state.TaskState.RUNNING)
            task['awaitingAnswer'] = False
            store.repo.save()
        if waitSec:
            return _blockWait(task, task.get('seq', 0), waitSec), 200
        return ({'ok': True, 'status': 'running'}), 202
    if status in ('closed', 'cancelled'):
        return ({'error': '会话已结束，请新建任务'}), 409
    if not task.get('sessionId'):
        return ({'error': '会话不可恢复，请新建任务'}), 409
    with store.repo.lock:
        task['awaitingAnswer'] = False
        if status in ('failed', 'interrupted'):
            task['error'] = ''
            task['resume'] = True
        store.repo.save()
    afterSeq = task.get('seq', 0)
    try:
        runner._resumeWithMessage(task, text)
    except RuntimeError as e:
        return ({'error': str(e)}), 409
    if waitSec:
        return _blockWait(task, afterSeq, waitSec), 200
    return ({'ok': True, 'status': 'queued'}), 202


def _enqueueMessage(task, text, steer=False, by=''):
    """消息入持久化队列（R5-5）：steer 插队首，其余追加队尾。

    队列挂在 task dict 上，随 repo.save() 落盘——web 重启后 resume 时由
    runner 清队投递，主控客户端不再需要自己排队。by（批次 P3 补 4）：显式
    发信人（sweeper 传 '收件箱'）；缺省空 = 按调用方令牌名/面板，行为不变。
    返回 (item, position)。"""
    item = {'id': uuid.uuid4().hex[:12], 'text': text, 'at': store._now(),
            'by': by or (getattr(g, 'agentTokenName', '') or '面板'),
            'steer': bool(steer)}
    with store.repo.lock:
        mq = task.setdefault('messageQueue', [])
        if steer:
            mq.insert(0, item)
        else:
            mq.append(item)
        store.repo.save()
        return item, mq.index(item) + 1


@blueprint.route('/api/tasks/<taskId>/messages', methods=['GET'])
@taskRoute
def taskQueuedMessages(task, taskId):
    """排队中的消息（只列未投递的；已投递的看事件流的 user 事件）。"""
    with store.repo.lock:
        items = [dict(m) for m in (task.get('messageQueue') or [])]
    return jsonify({'items': items, 'count': len(items)})


@blueprint.route('/api/tasks/<taskId>/messages/<mid>', methods=['DELETE'])
@taskRoute
def taskQueuedMessageDelete(task, taskId, mid):
    with store.repo.lock:
        mq = task.get('messageQueue') or []
        idx = next((i for i, m in enumerate(mq)
                    if m.get('id') == mid), None)
        if idx is None:
            return jsonify({'error': '排队消息不存在或已投递'}), 404
        mq.pop(idx)
        remaining = len(mq)
        store.repo.save()
    store.repo.append_event(task, 'status',
                 text='排队消息已撤回（原第 %d 位）' % (idx + 1))
    return jsonify({'ok': True, 'count': remaining})


@blueprint.route('/api/tasks/<taskId>/event/<int:seq>')
@taskRoute
def taskEvent(task, taskId, seq):
    # 补丁行（tool_args_patch）由 eventBySeq 按 targetSeq 应用、不当事件返回
    event = task_events.eventBySeq(store.repo.log_path(task), seq)
    if event is not None:
        return jsonify({'event': event})
    for e in task.get('events', []):
        if e.get('seq') == seq:
            return jsonify({'event': e})
    return jsonify({'error': '事件不存在'}), 404


@blueprint.route('/api/tasks/<taskId>/mode', methods=['POST'])
@taskRoute
def taskMode(task, taskId):
    data = request.get_json(force=True, silent=True) or {}
    mode = (data.get('mode') or '').lower()
    if mode not in ('auto', 'default', 'plan', 'yolo'):
        return jsonify({'error': 'mode 只能是 auto / default / plan / yolo'}), 400
    with store.repo.lock:
        if task.get('status') == 'running':
            return jsonify({'error': '这一轮还在执行，等结束再切换模式'}), 409
    client = (store.repo.agentOf(taskId) or {}).get('client')
    text = '模式将在下次唤醒时生效: ' + mode
    if client is not None and callable(getattr(client, 'set_mode', None)):
        try:
            client.set_mode(mode)
        except Exception as e:
            return jsonify({'error': str(e)[:300]}), 502
        text = '模式已切换: ' + mode
    with store.repo.lock:
        task['mode'] = mode
        store.repo.save()
    store.repo.append_event(task, 'status', text=text)
    return jsonify({'ok': True, 'mode': mode})


@blueprint.route('/api/tasks/<taskId>/close', methods=['POST'])
@taskRoute
def closeTask(task, taskId):
    payload, code = closeTaskCore(task)
    return jsonify(payload), code


def closeTaskCore(task):
    """结束会话（/close 与工作线轮换共用）。返回 (payload, status)。"""
    taskId = task.get('id') or ''
    forced = False
    # 批次 P3：重复关闭（进来就已是终态）不重复报收件箱（触发点 5）
    wasEnded = (task.get('status') or '') in ('closed', 'cancelled')
    with store.repo.lock:
        agent = store.repo.agentOf(taskId)
        task['closedByUser'], task['pausedBy'], task['resumePendingConfirm'], task['waitingReason'] = True, '', False, ''
        # 批次 G1：submit_result 会话令牌随任务关闭作废（runner 线程退出
        # 时也会吊销；双路径幂等）
        task_result_mcp.revokeTask(taskId)
    if agent:
        runner._denyPendingPermission(agent)
        agent['queue'].put({'type': 'close'})
        client = agent.get('client')
        # 三类客户端（KimiAcp/RemoteAcpClient/FederationTaskClient）都有
        # cancel：不主动掐断回合，Kimi 会在权限被拒后继续尝试别的做法，
        # 任务就长时间停在 running（R4 验收：871e615e3416）
        if client is not None and hasattr(client, 'cancel'):
            try:
                client.cancel()
            except Exception:
                pass
        # 等托管线程落地终态（通常瞬时）；超时也如实返回当前状态
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            store.repo.load()
            with store.repo.lock:
                status = task.get('status') or ''
            if status in ('closed', 'cancelled', 'failed', 'paused',
                          'interrupted'):
                break
            time.sleep(0.2)
        # 兜底（2026-11-13 实测）：cancel 停不下卡在工具调用里的回合——任务
        # 停在 running、名额不释放。硬停：close() 终止客户端进程（ terminate→kill），
        # 仍不落地就强制置 CANCELLED，响应标明 forced。
        with store.repo.lock:
            stillRunning = (task.get('status') or '') in ('running', 'queued')
        if stillRunning:
            forced = True
            if client is not None and hasattr(client, 'shutdown'):
                # 用户明确 close：node 侧 worker 一并回收（反馈 d248ed6c：
                # close 后 worker 继续烧 CPU）
                try:
                    client.shutdown()
                except Exception:
                    pass
            if client is not None and hasattr(client, 'close'):
                try:
                    client.close()
                except Exception:
                    pass
            hard = time.monotonic() + 5
            while time.monotonic() < hard:
                with store.repo.lock:
                    if (task.get('status') or '') not in ('running', 'queued'):
                        break
                time.sleep(0.2)
            with store.repo.lock:
                if (task.get('status') or '') in ('running', 'queued'):
                    task_state.transition(task, task_state.TaskState.CANCELLED,
                                          'close 强制终止（回合未返回结果）')
                    task['endedAt'] = store._now()
                    store.repo.append_event(task, 'status', text='已强制终止')
    else:
        task_state.transition(task, task_state.TaskState.CLOSED)
        task['endedAt'] = store._now()
        store.repo.append_event(task, 'status', text='会话已结束')
    # 批次 DR：终态落地后按 sessionId 补杀节点侧持锁 kimi（幂等；否则锁
    # 残留，接回即 "in use"——fork 与直接接管都认这把锁）。接回失败的任务
    # 可能还没写下 sessionId，用原始 kimiSessionId 兜底（反馈 db1a1f25）。
    nodeSession = task.get('sessionId') or task.get('kimiSessionId') or ''
    if nodeSession:
        from modules.agent_nodes import shutdownNodeSession
        if not shutdownNodeSession(task.get('node') or 'local', nodeSession):
            log.info('close %s: node session %s not released', taskId,
                     nodeSession[:20])
    # close 语义：返回终态（已 cancel 的保持 cancelled）
    payload = {'ok': True, 'status': task.get('status')}
    if forced:
        payload['forced'] = True
    # 批次 P3 触发点（2026-11-14）：用户关闭下属任务 → 主管收件箱 failure
    if not wasEnded:
        leads_inbox.emit(task, 'failure', '任务 %s 被关闭' % task['id'][:8])
    return payload, 200


@blueprint.route('/api/tasks/<taskId>/answer', methods=['POST'])
@taskRoute
def taskAnswer(task, taskId):
    """L2：主管答复下属的提问——审批按"允许"放行，答复 steer 立即投递。

    主管令牌只许答复自己子树里的任务（task.lead == 令牌绑的主管）；网页会话
    均可。请求体 {"requestId", "text"}；requestId 对不上当前挂起的审批 → 409。
    """
    data = request.get_json(force=True, silent=True) or {}
    requestId = str(data.get('requestId') or '')
    text = (data.get('text') or '').strip()
    if not requestId:
        return jsonify({'error': '缺少 requestId（要答复的那条提问）'}), 400
    if not text:
        return jsonify({'error': 'text 不能为空'}), 400
    if len(text) > 8000:
        return jsonify({'error': 'text 过长'}), 400
    tokenName = getattr(g, 'agentTokenName', '') or ''
    if tokenName and str(task.get('lead') or '') != (getattr(g, 'agentLead', '') or ''):
        return jsonify({'error': '只有任务所属主管的令牌能答复（task.lead=%s）'
                         % (task.get('lead') or '(无)')}), 403
    payload, code = runner.answerPermission(task, requestId, text,
                                            by='主管答复')
    return jsonify(payload), code


@blueprint.route('/api/tasks/<taskId>/permission', methods=['POST'])
@taskRoute
def taskPermission(task, taskId):
    data = request.get_json(force=True, silent=True) or {}
    requestId = str(data.get('requestId') or '')
    optionId = str(data.get('optionId') or '')
    deny = bool(data.get('deny'))
    with store.repo.lock:
        agent = store.repo.agentOf(taskId)
        perm = agent.get('perm') if agent else None
        if not perm or perm.get('requestId') != requestId:
            return jsonify({'error': '授权请求已失效'}), 409
        # 续接后 ACP requestId 会重编号：同一任务事件流可能有同号旧审批。
        # 调用方可带事件 seq 或 permKey 精确点名；旧 requestId-only 调用兼容。
        seq = data.get('seq')
        permKey = data.get('permKey') or data.get('perm_key')
        if seq is not None and str(perm.get('seq') or '') != str(seq):
            return jsonify({'error': '授权请求已失效（seq 不匹配）'}), 409
        if permKey and str(perm.get('permKey') or '') != str(permKey):
            return jsonify({'error': '授权请求已失效（permKey 不匹配）'}), 409
        if deny:
            optionId = '__deny__'
        else:
            valid = [o.get('optionId') for o in perm.get('options') or []]
            if optionId not in valid:
                return jsonify({'error': '无效的选项'}), 400
        agent['permDecision']['value'] = optionId
        # 批次 A（A4-4）：谁批的留痕——结果事件（permission_result）带 by：
        # 主管令牌名（主管经令牌通道批准）或「面板」（用户在面板批准）
        agent['permDecision']['by'] = getattr(g, 'agentTokenName', '') or '面板'
        agent['permEvent'].set()
    waitSec = _parseWaitSeconds(data.get('wait'))
    if waitSec:
        # 审批完直接等下一个决策点/回合结束（R4-3）
        with store.repo.lock:
            afterSeq = task.get('seq', 0)
        return jsonify(_blockWait(task, afterSeq, waitSec,
                                  ignorePendingRequestId=requestId)), 200
    return jsonify({'ok': True})


@blueprint.route('/api/tasks/<taskId>/log')
@taskRoute
def taskLog(task, taskId):
    path = store.repo.log_path(task)
    if not os.path.isfile(path):
        return jsonify({'error': '暂无日志'}), 404
    download = request.args.get('download') in ('1', 'true')
    return send_file(path, mimetype='application/x-ndjson', as_attachment=download,
                     download_name=taskId + '.jsonl')


@blueprint.route('/api/tasks/<taskId>/download')
@taskRoute
def downloadResult(task, taskId):
    rel = request.args.get('path') or ''
    workspace = os.path.abspath(task['workspace'])
    full = os.path.abspath(os.path.join(workspace, rel))
    if not fsutil.isUnder(full, workspace):
        return jsonify({'error': '非法路径'}), 403
    if not os.path.isfile(full):
        return jsonify({'error': '文件不存在'}), 404
    return send_file(full, as_attachment=True, download_name=os.path.basename(full))


@blueprint.route('/api/tasks/files', methods=['POST'])
def uploadTaskFile():
    """智能体文件投递（§7b 过渡）：上传到本机暂存区，路径塞进 paths 用。

    等本机 exec/sftp 全等价上线后，这条只是便利通道，不是唯一路径。
    """
    data = request.get_json(force=True, silent=True) or {}
    name = staging.safeAttachmentName(data.get('name'))
    if not name:
        return jsonify({'error': 'name 必须是纯文件名（无路径分隔符，≤120 字符）'}), 400
    try:
        raw = fsutil.decodeBase64(data.get('contentB64'))
    except ValueError:
        return jsonify({'error': 'contentB64 不是合法 base64（已拒绝写入）'}), 400
    if len(raw) > store.MAX_UPLOAD_MB * 1024 * 1024:
        return jsonify({'error': '文件超过 %dMB 上限' % store.MAX_UPLOAD_MB}), 413
    try:
        path = staging.saveStagedStream(name, io.BytesIO(raw),
                                        store.MAX_UPLOAD_MB * 1024 * 1024, store.taskRoot())
    except ValueError as e:
        return jsonify({'error': str(e)}), 413
    except OSError as e:
        return jsonify({'error': str(e)}), 500
    tokenName = getattr(g, 'agentTokenName', '')
    if tokenName:
        events.log('agent.task.upload', tokenName, 'ok',
                   '%s (%d bytes)' % (name, len(raw)), request.remote_addr,
                   **_agentOnBehalfOf())
    return jsonify({'ok': True, 'path': os.path.abspath(path),
                    'size': len(raw),
                    'hint': '把该 path 放进 POST /api/tasks 的 paths 数组即可作为任务输入'})


@blueprint.route('/api/tasks/<taskId>/policy', methods=['POST'])
@taskRoute
def taskPolicyUpdate(task, taskId):
    """更新审批边界（R4-1/R4-2）：只影响下一次调用，挂起中的审批不重判。"""
    data = request.get_json(force=True, silent=True) or {}
    policy = data.get('policy', data)
    try:
        normalized = task_policy.validatePolicy(policy)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    with store.repo.lock:
        if task.get('status') == 'running':
            return jsonify({'error': '这一轮还在执行，回合结束再更新边界'}), 409
        task['policy'] = normalized
        store.repo.save()
    store.repo.append_event(task, 'status', text='审批边界已更新: '
                            + json.dumps(normalized, ensure_ascii=False)[:200])
    with store.repo.lock:
        agent = store.repo.agentOf(taskId)
    client = agent.get('client') if agent else None
    if normalized and hasattr(client, 'set_policy'):
        try:
            client.set_policy(normalized)
        except Exception as e:
            store.repo.append_event(task, 'status',
                         text='边界已更新，但对端同步失败: %s' % str(e)[:160])
    return jsonify({'ok': True, 'policy': normalized})


def register(app):
    store._ensureRoot()
    store.repo.load()
    log.info('agent tasks root=%s', store.taskRoot())
