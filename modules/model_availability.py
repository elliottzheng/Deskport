# -*- coding: utf-8 -*-
"""模型可用性呈现与门禁（R4-10）。

探测本体在 agent_node/model_probe.py（node 侧托管，明确失败 24h 缓存、
超时 60s 短缓存）；本模块只做 web 侧的三件事：
- nodeModelStatus(name): 执行点的 {modelStatus, usableModels}（来自
  /health 缓存；本机执行点未启用时明确报错，不做 web 内探测兜底）
- probeNodeModels(name, models): 手动触发探测，转发到 node / 联邦成员
- modelGate(node, model): 建任务门禁——已知 usable=false 拒绝，没探测过的放行
- modelPreflight(node, model): 工作项创建前的同步预检——未知模型只探当前模型
"""
import re
import time
import urllib.parse

import config

MODEL_PROBE_TIMEOUT_RETRY_SEC = 60


def _nullEntry():
    return {'usable': None, 'checkedAt': 0, 'error': ''}


def _isTimeout(item):
    item = item or {}
    return (item.get('reason') == 'timeout'
            or str(item.get('error') or '').startswith('探测超时'))


def _visibleStatus(item):
    out = dict(item)
    try:
        expired = (int(time.time() * 1000) - int(out.get('checkedAt') or 0)
                   >= MODEL_PROBE_TIMEOUT_RETRY_SEC * 1000)
    except (TypeError, ValueError):
        expired = False
    if _isTimeout(out) and expired:
        out['usable'] = None
        out['retryAfterSec'] = 0
    return out


def nodeModelStatus(name):
    """执行点的探测状态：只列已探测的（usable≠null），未探测的不占字节
    （R5-4 瘦身）。探测能力未上线（旧 node/成员）= 空表。"""
    from modules.agent_nodes import _healthModelsCached, nodeCacheKey, nodeModelsFor
    wanted = nodeCacheKey(str(name or '').strip() or 'local')
    models, _default = nodeModelsFor(wanted)
    status = _healthModelsCached().get(wanted, {}).get('modelStatus') or {}
    visible = {m: _visibleStatus(status[m]) for m in sorted(status)}
    usableModels = sorted(m for m, v in visible.items() if v.get('usable') is True)
    modelStatus = {m: v for m, v in visible.items()
                   if v.get('usable') is not None}
    return {'modelStatus': modelStatus, 'usableModels': usableModels}


def modelGate(node, model):
    """建任务门禁。model 已知 false → (拒绝理由, 可用性)；否则 (None, 可用性)。

    只拦「显式指定」的模型——没传 model 时落执行点默认，不在此拦截
    （规格如此：指定的 model 才 400）。usable=null（没探测/过期）放行。
    """
    model = str(model or '').strip()
    if not model:
        return None, {'modelStatus': {}, 'usableModels': []}
    avail = nodeModelStatus(node)
    item = avail['modelStatus'].get(model)
    if item and item.get('usable') is False:
        return _unavailableReason(node, model, avail), avail
    return None, avail


MODEL_PREFLIGHT_GRACE_SEC = 5
MODEL_PREFLIGHT_TIMEOUT_SEC = MODEL_PREFLIGHT_GRACE_SEC + config.MODEL_PROBE_TIMEOUT_SEC
MODEL_PREFLIGHT_POLL_SEC = 0.5
LOCAL_PROBE_DISABLED_ERROR = '本机执行点未启用（localAgentNodePort=0），无法探测模型'


def modelPreflightTimeoutSec():
    """工作项预检总时限 = 生效探测超时 + 5 秒轮询/传输余量。"""
    return config.getModelProbeTimeoutSec() + MODEL_PREFLIGHT_GRACE_SEC


def _timeoutSeconds(item):
    try:
        value = int(item.get('timeoutSec') or 0)
    except (TypeError, ValueError):
        value = 0
    if value:
        return value
    match = re.search(r'探测超时\((\d+)s\)', str(item.get('error') or ''))
    return int(match.group(1)) if match else config.getModelProbeTimeoutSec()


def _unavailableReason(node, model, avail):
    item = avail['modelStatus'].get(model) or {}
    if _isTimeout(item):
        retry = int(item.get('retryAfterSec') or 0)
        wait = ('约 %d 秒后可重试，或手动强制探测' % retry) if retry else \
            '可稍后重试，或手动强制探测'
        return ('执行点 %s 的模型 %s 探测超时(%ds)；%s；已验证可用: %s'
                % (str(node or 'local'), model, _timeoutSeconds(item), wait,
                   ', '.join(avail['usableModels']) or '（无）'))
    return ('执行点 %s 的模型 %s 可用性探测失败：不可用（%s）；已验证可用: %s'
            % (str(node or 'local'), model, item.get('error') or '原因未知',
               ', '.join(avail['usableModels']) or '（无）'))


def nodeModelDecl(name=''):
    """执行点模型声明；延迟导入节点注册表，供工作项预检复用。"""
    from modules.agent_nodes import nodeModelDecl as decl
    return decl(name)


def _refreshNodeHealth(name):
    """只刷新当前执行点的 /health 缓存，不触发其它节点或模型探测。"""
    from modules import agent_nodes as nodes, node_path, task_node
    wanted = str(name or '').strip() or 'local'
    if task_node.isFederationNode(wanted):
        from modules.tasks_federation import resolveFederationNode
        _member, info, error, _status = resolveFederationNode(
            wanted, timeout=5, withStatus=True)
        if error:
            return False
        nodes.cacheNodeInfo(wanted, info)
        return True
    node = nodes.findNode(wanted)
    if node is not None:
        try:
            status, data = nodes.nodeRequest(node, 'GET', '/health', timeout=5)
        except Exception:
            return False
    else:
        from modules.federation_node_health import fetchLocalHealth
        from modules.tasks_federation import _memberCall, findFederationMember
        member = findFederationMember(wanted)
        if member is None:
            return False
        try:
            status, data = fetchLocalHealth(
                member, lambda m, method, path, timeout=30:
                _memberCall(m, method, path, timeout=5))
        except Exception:
            return False
    if status != 200 or not isinstance(data, dict):
        return False
    with nodes._healthModelsLock:
        merged = dict(nodes._healthModels.get('data') or {})
        merged[wanted] = node_path.platformEntry(data)
        nodes._healthModels['data'] = merged
        nodes._healthModels['at'] = time.monotonic()
    return True


def modelPreflight(node, model, timeoutSec=None):
    """工作项创建前的同步模型预检，返回 (拒绝理由, 可用性)。

    已缓存 true/false 直接结论；未探测只请求当前显式模型，并在总时限内轮询。
    缺省总时限 = config.modelProbeTimeoutSec + 5 秒，保证不早于节点探测结束。
    探测端点 404/405 是旧节点/旧成员的兼容分支；localAgentNodePort=0 的本机
    503 是无探测通道的兼容分支。两者均沿用旧行为放行，不是把未知状态当可用；
    其他失败与超时都明确拒绝。
    """
    model = str(model or '').strip()
    wanted = str(node or '').strip() or 'local'
    if not model:
        return None, {'modelStatus': {}, 'usableModels': []}
    avail = nodeModelStatus(node)
    item = avail['modelStatus'].get(model)
    if item and item.get('usable') is True:
        return None, avail
    if item and item.get('usable') is False:
        return _unavailableReason(node, model, avail), avail

    if timeoutSec is None:
        timeoutSec = modelPreflightTimeoutSec()
    deadline = time.monotonic() + max(0.0, float(timeoutSec))
    timeoutText = ('模型可用性探测超时(%ds)，请稍后重试或手动探测'
                   % max(0, int(float(timeoutSec))))
    try:
        status, data = probeNodeModels(node, [model])
    except Exception as e:
        return ('模型可用性探测请求失败：%s；请稍后重试或手动探测' % e), avail
    if status in (404, 405):
        # 兼容分支：旧节点/旧成员没有探测端点，不能因此阻止创建工作项。
        return None, avail
    if (status == 503 and wanted == 'local'
            and config.getLocalAgentNodePort() == 0
            and isinstance(data, dict)
            and data.get('error') == LOCAL_PROBE_DISABLED_ERROR):
        # 兼容分支：local 未启用托管 node，属于无探测通道；不是把未知状态
        # 当可用。仅放行这一种 503，远端 503、连接失败和超时仍拒绝。
        return None, avail
    if not 200 <= status < 300:
        detail = str(data.get('error') or '').strip() if isinstance(data, dict) else ''
        return ('模型可用性探测失败（HTTP %s）%s；请稍后重试或手动探测'
                % (status, '：' + detail if detail else '')), avail

    while True:
        avail = nodeModelStatus(node)
        item = avail['modelStatus'].get(model)
        if item and item.get('usable') is True:
            return None, avail
        if item and item.get('usable') is False:
            return _unavailableReason(node, model, avail), avail
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return timeoutText, avail
        # 探测端点仅入队；结果异步写入 /health，轮询时定向刷新当前节点缓存。
        _refreshNodeHealth(node)
        avail = nodeModelStatus(node)
        item = avail['modelStatus'].get(model)
        if item and item.get('usable') is True:
            return None, avail
        if item and item.get('usable') is False:
            return _unavailableReason(node, model, avail), avail
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return timeoutText, avail
        time.sleep(min(MODEL_PREFLIGHT_POLL_SEC, remaining))


def probeNodeModels(name, models=None, timeoutSec=None):
    """手动触发探测；返回 (status_code, data)。models 空 = 该执行点声明全部。

    timeoutSec 缺省取 config.modelProbeTimeoutSec，并透传给节点/联邦成员；
    节点侧仍把单次调用限制在 5–600 秒。
    """
    wanted = str(name or '').strip() or 'local'
    timeout = (config.getModelProbeTimeoutSec() if timeoutSec is None
               else config.normalizeModelProbeTimeoutSec(timeoutSec))
    payload = {'models': [str(m) for m in (models or [])], 'timeout': timeout}
    from modules import task_node
    from modules.agent_nodes import findNode, nodeRequest
    if task_node.isFederationNode(wanted):
        from modules.tasks_federation import _memberCall, resolveFederationNode
        member, info, error, status = resolveFederationNode(wanted, timeout=5)
        if error:
            return status, error
        path = '/api/tasks/nodes/%s/probe' % urllib.parse.quote(info['name'], safe='')
        return _memberCall(member, 'POST', path, payload, timeout=15)
    node = findNode(wanted)
    if node is None:
        local = config.getLocalAgentNode()
        if local is not None and local['name'] == wanted:
            node = local
    if node is not None:
        return nodeRequest(node, 'POST', '/api/probe-models', payload, timeout=15)
    from modules.tasks_federation import _memberCall, findFederationMember
    member = findFederationMember(wanted)
    if member is not None:
        # 成员转发到它自己的 local 执行点（成员同版才有该路由，旧版 404 透传）
        return _memberCall(member, 'POST', '/api/tasks/nodes/local/probe',
                           payload, timeout=15)
    if wanted == 'local':
        # 没有本机 node 就没有探测通道；不再退回 web 内 stdio prober
        return 503, {'error': LOCAL_PROBE_DISABLED_ERROR}
    return 404, {'error': '节点不存在'}


def autoProbeEnabled():
    """modelProbe 开关（R5-4 反转）：config.modelProbe 显式 true 才恢复
    后台自动探测（启动/定时/近 7 天）；缺省 false = 零自动探测，只有
    显式调用 POST /probe 才花 token。"""
    return config.load().get('modelProbe') is True


_lastNudge = 0.0


def nudgeDefaultProbes(nodesResult):
    """modelProbe=true 时：web 侧把「defaultModel + 近 7 天任务用过的」推给
    各执行点补测（force=False，节点侧 24h 内测过的自动跳过）。

    node 自己的近 7 天口径只看得到自己会话存档（存量条目没有 model 字段，
    kimi session list 也不含 model），web 任务库才是完整的用量来源。
    由 agent_nodes._refreshHealthModels 的后台刷新线程调用（非请求路径），
    10 分钟至多一轮。缺省关闭（modelProbe=false 直接返回，零探测）。
    """
    global _lastNudge
    if not autoProbeEnabled():
        return
    now = time.monotonic()
    if now - _lastNudge < 600:
        return
    _lastNudge = now
    from modules import task_node
    from modules.agent_nodes import findNode, nodeRequest
    from modules.tasks_federation import _memberCall, findFederationMember
    timeout = config.getModelProbeTimeoutSec()
    for name, entry in (nodesResult or {}).items():
        desired = [m for m in ([entry.get('default')] +
                               recentTaskModels(name)) if m]
        if not desired:
            continue
        node = findNode(name)
        if node is None:
            local = config.getLocalAgentNode()
            if local is not None and local['name'] == name:
                node = local
        try:
            parts = task_node.federationNodeParts(name)
            if parts is not None:
                member = findFederationMember(parts[0])
                if member is not None:
                    path = '/api/tasks/nodes/%s/probe' % urllib.parse.quote(parts[1], safe='')
                    _memberCall(member, 'POST', path,
                                {'models': desired, 'timeout': timeout}, timeout=8)
                continue
            if node is not None:
                nodeRequest(node, 'POST', '/api/probe-models',
                            {'models': desired, 'timeout': timeout}, timeout=5)
                continue
            member = findFederationMember(name)
            if member is not None:
                _memberCall(member, 'POST', '/api/tasks/nodes/local/probe',
                            {'models': desired, 'timeout': timeout}, timeout=8)
        except Exception:
            continue   # 节点离线/隧道瞬断：下一轮刷新再试


def recentTaskModels(node, days=7, cap=8):
    """web 任务库里该执行点近 7 天用过的模型（最新优先、去重、限量）。

    覆盖本机/agent node/联邦成员的建任务历史；node 侧自扫只看得到自己的
    会话存档，两处口径互补。
    """
    try:
        from modules import task_node
        from modules import tasks_store as store
        store.repo.load()
        cutoff = time.time() * 1000 - days * 86400 * 1000
        with store.repo.lock:
            items = sorted(store.repo.list(),
                           key=lambda x: -(x.get('createdAt') or 0))
        seen = []
        for t in items:
            if task_node.of(t) != node:
                continue
            model = str(t.get('model') or t.get('modelEffective') or '').strip()
            if model and model not in seen and (t.get('createdAt') or 0) >= cutoff:
                seen.append(model)
        return seen[:cap]
    except Exception:
        return []
