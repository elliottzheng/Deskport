# -*- coding: utf-8 -*-
"""远端智能体节点：客户端 + 执行点分派注册 + 节点 API。

传输:
    直连 node url；配置 via=<SSH主机id> 时经 SSH 隧道（agent_tunnel）转发。
客户端:
    RemoteAcpClient 与 KimiAcp 同接口（start/prompt/cancel/set_mode/close），
    传输为 HTTP + 事件轮询；权限决策、事件展示、续跑全部复用任务层。
执行点:
    node 非 local 的任务在该执行点执行；workspace 仍是本机任务卡目录，
    cwd 是执行目录（远端目录由对端校验）。会话活在对端，web 重启可 resume。
"""
import json
import logging
import threading
import time
import urllib.error
import urllib.request

from flask import Blueprint

import config
from modules import (agent_busy, agent_node_health, node_conn, task_engines, task_node, task_result)
from modules.federation import node_health as federation_node_health
from modules.agent_tunnel import tunnelPort, dropTunnelsFor

blueprint = Blueprint('agent_nodes', __name__)
log = logging.getLogger('agent-nodes')

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- 节点寻址

def findNode(name):
    wanted = str(name or '').strip()
    local = config.getLocalAgentNode()
    if local is not None and local['name'] == wanted:
        return local
    for item in config.getAgentNodes():
        if item['name'] == wanted:
            return item
    return None


def listNodeNames():
    return [n['name'] for n in config.getAgentNodes()]


def knownNodeNames():
    """任务计数用：配置节点 + 已发现的联邦成员内复合节点。"""
    names = listNodeNames()
    with _healthModelsLock:
        names += [name for name in (_healthModels.get('data') or {})
                  if task_node.isFederationNode(name)]
    return list(dict.fromkeys(names))


def nodeCacheKey(name):
    """缓存键：联邦成员 id/name 与复合节点统一到成员 name。"""
    wanted = str(name or '').strip()
    parts = task_node.federationNodeParts(wanted)
    if parts is not None:
        member = findFederationMember(parts[0])
        if member is not None:
            return task_node.federationNodeName(member.get('name') or parts[0], parts[1])
    member = findFederationMember(wanted)
    return (member.get('name') or wanted) if member is not None else wanted


_healthModels = {'at': 0.0, 'data': {}}
_healthModelsLock = threading.Lock()


def _refreshHealthModels(rounds=8, interval=5):
    """拉取各 node /health 的 models 字段（新版 node 自动上报 kimi 模型清单）。

    同时收平台声明（os/shells/defaultCwd，批次 NODE-OS）与允许根 cwdRoots
    （批次 B3）：派活前按 os 校验 cwd 语法、按 cwdRoots 校验 cwd 是否越界、
    投附件按 os 选路径分隔符、UI 占位符跟着变。联邦成员额外查它
    自己的 /api/tasks/nodes——成员的 local 节点（模型 + 平台 + 允许根）
    即成员可提供的一切（第三轮反馈：i7-4710MQ 之前一直 selectable=false）。

    node 重启/隧道瞬断会让个别探测失败——整体持续重试直到全部应答或
    轮数用尽，不再一轮失败就把空缓存钉死 60 秒（第三批上线实测踩坑：
    ai-xmyz 升级后 1 分钟 modelSelectable 仍为 false）。"""
    targets = list(config.getAgentNodes())
    local = config.getLocalAgentNode()
    if local is not None:
        targets.append(local)
    members = list(config.getRemotes())
    for attempt in range(max(1, rounds)):
        result = {}
        for node in targets:
            try:
                status, data = nodeRequest(node, 'GET', '/health', timeout=10)
            except Exception:
                continue
            if status == 200 and isinstance(data, dict):
                result[node['name']] = agent_node_health.seenEntry(data)
        memberOk = 0
        for member in members:
            try:
                from modules.federation.node_health import (
                    fetchLocalHealth, fetchMemberNodes, memberAgentNodes)
                from modules.tasks_federation import _memberCall
                timeout = federation_node_health.MEMBER_NODES_TIMEOUT
                status, listing = fetchMemberNodes(member, _memberCall, timeout=timeout)
                if status != 200:
                    continue
                infos = memberAgentNodes(listing)
                if infos and any('modelStatus' not in n for n in infos):
                    status, listing = fetchMemberNodes(
                        member, _memberCall, timeout=timeout, withStatus=True)
                    if status != 200:
                        continue
                localStatus, data = fetchLocalHealth(
                    member, _memberCall, timeout=timeout, listing=listing)
                if localStatus == 200 and isinstance(data, dict):
                    result[member['name']] = agent_node_health.seenEntry(data)
                    memberOk += 1
                for info in memberAgentNodes(listing):
                    name = task_node.federationNodeName(member['name'], info['name'])
                    result[name] = agent_node_health.seenEntry(info)
            except Exception:
                continue
        with _healthModelsLock:
            merged = dict(_healthModels.get('data') or {})
            merged.update(result)
            _healthModels['data'] = merged
            _healthModels['at'] = time.monotonic()
        directOk = sum(1 for node in targets if node['name'] in result)
        if directOk + memberOk >= len(targets) + len(members):
            break
        time.sleep(interval)
    # R5-4：刷新完成后把 default+近 7 天推给各节点补测（默认探测的 web 侧半边）
    try:
        from modules.model_availability import nudgeDefaultProbes
        nudgeDefaultProbes(result)
    except Exception:
        pass


def _healthModelsCached(maxAgeSec=60):
    """返回缓存；过期则触发后台刷新（接口立即返回旧值，不阻塞）。"""
    if time.monotonic() - _healthModels['at'] > maxAgeSec:
        threading.Thread(target=_refreshHealthModels, daemon=True).start()
    with _healthModelsLock:
        return dict(_healthModels['data'])


def cacheNodeInfo(name, data):
    """成员节点列表/健康接口上报 → 平台与模型缓存（复合名同键）。

    普通成员列表不带探测字段时保留已知状态；显式带上字段才覆盖。
    """
    wanted = nodeCacheKey(name)
    if not wanted:
        return
    with _healthModelsLock:
        merged = dict(_healthModels.get('data') or {})
        previous = merged.get(wanted) or {}
        fields = data if isinstance(data, dict) else {}
        entry = agent_node_health.seenEntry(data)
        for key in ('modelStatus', 'usableModels'):
            if key not in fields and key in previous:
                entry[key] = previous[key]
        merged[wanted] = entry
        _healthModels['data'] = merged
        _healthModels['at'] = time.monotonic()


def nodeModelsFor(name, entry=None):
    """执行点模型清单：显式白名单优先，否则用 /health 自动发现补齐。"""
    wanted = nodeCacheKey(name)
    if entry is None:
        entry = findNode(wanted) or findFederationMember(wanted) or {}
    return agent_node_health.resolveModels(entry, _healthModelsCached().get(wanted, {}))


def nodeHealth(name):
    lastSeen, online = agent_node_health.nodeHealth(
        name, lambda key: _healthModelsCached().get(key, {}))
    return lastSeen or None, online

def nodeModelEffortsMap(name):
    return dict(_healthModelsCached().get(nodeCacheKey(name), {}).get('modelEfforts') or {})


def nodeModelEfforts(name, model):
    """执行点上报的某模型可选 effort 列表；node 未上报返回 []（视为未知）。"""
    return list(nodeModelEffortsMap(name).get(model or '') or [])


def shutdownNodeSession(nodeName, sessionId):
    """释放 node 侧会话（终止持锁的 kimi 进程），按 sid 或 kimiSessionId。

    web 重启后任务的 agent 已不在内存，close 只剩 kimiSessionId 可用——
    node 的 DELETE 按 kimiSessionId 兜底查找（R4-5 余项 A）。best-effort：
    找不到执行点/已下线时静默返回 False。"""
    wanted = str(nodeName or '').strip() or 'local'
    node = findNode(wanted)
    if node is None:
        return False
    try:
        status, _data = nodeRequest(node, 'DELETE', '/api/sessions/%s' % sessionId,
                                    timeout=15)
        return status == 200
    except Exception:
        return False


def nodeModelDecl(name=''):
    """执行点的模型声明：{name, models 可选清单, default}。

    name 空或 local = 本机执行点（本机 agent node）。
    优先级：config 显式声明 → node /health 自动上报（新版 node）→
    本机 kimi config.toml 自动发现。全空 = 该节点不能选模型（§7.5）。
    """
    wanted = str(name or '').strip()
    if task_node.isFederationNode(wanted):
        key = nodeCacheKey(wanted)
        models, default = nodeModelsFor(key, {})
        return {'name': key, 'models': models, 'default': default}
    if not wanted or wanted == 'local':
        local = config.getLocalAgentNode()
        if local is None:
            models, default = nodeModelsFor('local', {'name': 'local'})
            return {'name': 'local', 'models': models, 'default': default}
        models, default = nodeModelsFor(local['name'], local)
        return {'name': local['name'], 'models': models, 'default': default}
    target = findNode(wanted) or findFederationMember(wanted)
    if target is None:
        return {'name': wanted, 'models': [], 'default': ''}
    models, default = nodeModelsFor(wanted, target)
    return {'name': target.get('name') or wanted,
            'models': models, 'default': default}


def nodeRequest(node, method, path, payload=None, timeout=30, retry=True):
    """node API 调用；返回 (status, data)。

    连接被掐（SSH 空闲被掐/隧道断开/重启窗口）的重试策略在 node_conn：
    重建隧道后退避重试——请求未达 node 时重发无害；已达但响应丢失时
    node 端 409 兜底（反馈 449f673a：只立即重试一次，连接仍死就把
    续接中的任务判 failed）。retry=False 用于设置页健康探测：只发一次，
    并以 timeout 为总等待上限（含 SSH 建隧道时间），超时立即返回失败。
    """
    if retry:
        return node_conn.requestWithRetry(
            lambda: _nodeRequestOnce(node, method, path, payload, timeout),
            lambda: dropTunnelsFor(node), method, path)
    result = []
    done = threading.Event()

    def run():
        try:
            result.append((True, _nodeRequestOnce(node, method, path, payload, timeout)))
        except Exception as exc:
            result.append((False, exc))
        finally:
            done.set()

    threading.Thread(target=run, daemon=True).start()
    if not done.wait(timeout):
        raise TimeoutError('节点请求超过 %s 秒' % timeout)
    ok, value = result[0]
    if ok:
        return value
    raise value


def _nodeRequestOnce(node, method, path, payload, timeout):
    base = node['url']
    if node.get('via'):
        base = 'http://127.0.0.1:%d' % tunnelPort(node)
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8') \
        if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header('X-Agent-Token', node.get('token') or '')
    req.add_header('Content-Type', 'application/json')
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode('utf-8', 'replace'))
        except ValueError:
            return e.code, {}


# ---------------------------------------------------------------- 客户端

class RemoteAcpClient(agent_busy.BusyPromptMixin):
    """KimiAcp 的 HTTP 传输版本：接口一致，任务层零改动复用。

    回合投递与 409 撞忙重投在 agent_busy.BusyPromptMixin（策略单独成模块）。
    """

    def __init__(self, cwd, on_update=None, on_permission=None,
                 mode='auto', prompt_timeout=1800, node='', model='',
                 kimi_session_id='', fork=True, on_status=None, effort='',
                 expects='', on_result=None, title=''):
        self.cwd = cwd
        self.on_update = on_update or (lambda update: None)
        self.on_permission = on_permission or self._defaultPermission
        self.on_status = on_status or (lambda text: None)
        self.on_result = on_result or (lambda event: None)
        self.mode = mode
        self.model = str(model or '').strip()
        self.effort = str(effort or '').strip()
        self.expects = str(expects or '').strip()
        self.title = str(title or '').strip()
        self.kimi_session_id = str(kimi_session_id or '').strip()
        self.fork = bool(fork)
        self.prompt_timeout = prompt_timeout
        self.node_name = node
        self.node_sid = ''
        self.session_id = ''
        self.agent_info = {}
        self.capabilities = {}
        self.stderr_lines = []
        self.exit_code = None
        self._turnEvent = threading.Event()
        self._stopReason = ''
        self._pendingTools = []
        self._closed = False
        self._cancelAsked = False
        self._lock = threading.Lock()

    @staticmethod
    def _defaultPermission(params):
        options = params.get('options') or []
        for kind in ('allow_always', 'allow_once'):
            for opt in options:
                if opt.get('kind') == kind:
                    return opt.get('optionId')
        return None

    def _node(self):
        node = findNode(self.node_name)
        if node is None:
            raise RuntimeError('agent node 不存在: %s' % self.node_name)
        return node

    # ---- lifecycle ----
    def start(self, session_id=None):
        node = self._node()
        # 批次 G1：mcp_servers 透传到 node；新版 front 改写 deskport 条目为
        # 127.0.0.1 按会话端点（提交面下沉，2026-11-30）
        payload = {'cwd': self.cwd, 'mode': self.mode, 'sessionId': session_id or '',
                   'model': self.model, 'expects': self.expects, 'wakeSource': getattr(self, 'wake_source', '') or '',
                   'mcpServers': getattr(self, 'mcp_servers', None) or []}
        if self.kimi_session_id:
            # 续接（有 sessionId）只 load：fork 显式 False；首次接手才按 self.fork
            payload['kimiSessionId'] = self.kimi_session_id
            payload['fork'] = bool(self.fork) and not session_id
        status, data = nodeRequest(node, 'POST', '/api/sessions',
                                   payload, timeout=300)
        if status != 200:
            raise RuntimeError('远端会话创建失败(%s): %s'
                               % (status, data.get('error') or data))
        self.node_sid = data.get('sid') or ''
        self.session_id = data.get('kimiSessionId') or ''
        if not self.node_sid or not self.session_id:
            raise RuntimeError('远端会话创建返回不完整: %s' % data)
        # 换手补救：旧 worker 落盘没送到的结果，走同一回调（rid 去重在任务层）
        for record in (data.get('pendingResults') or []):
            self.on_result(record)
        # R4-5a：attachSeq = 接手时刻 ring 水位，旧历史不重放
        self.attachSeq = int(data.get('attachSeq') or 0)
        self.replayCount = int(data.get('replayCount') or 0)
        threading.Thread(target=self._streamLoop, daemon=True).start()
        return self.session_id

    def _openStream(self, node, since, timeout=45):
        """打开 SSE 事件流；返回未读完的 response（逐行迭代）。"""
        base = node['url']
        if node.get('via'):
            base = 'http://127.0.0.1:%d' % tunnelPort(node)
        req = urllib.request.Request(
            base + '/api/sessions/%s/events/stream?since=%d' % (self.node_sid, since))
        req.add_header('X-Agent-Token', node.get('token') or '')
        return _opener.open(req, timeout=timeout)

    def _streamLoop(self):
        """SSE 长连接：事件到达即回调；断开自动重连（since 补差）。"""
        from modules import stream_backoff
        since, fails, c409 = getattr(self, 'attachSeq', 0), 0, 0
        while not self._closed:
            sessionEnded = False
            try:
                resp = self._openStream(self._node(), since)
                fails = c409 = 0
                for raw in resp:
                    line = raw.decode('utf-8', 'replace').strip()
                    if not line or line.startswith(':'):
                        continue   # 空行 / 心跳
                    if line.startswith('event:'):
                        sessionEnded = True   # node 标记会话已结束且事件推完
                        continue
                    if line.startswith('data: '):
                        try:
                            event = json.loads(line[6:])
                        except ValueError:
                            continue
                        since = max(since, event.get('seq', 0))
                        self._handleEvent(event)
                if sessionEnded:
                    return   # 进程已退出且事件推完，无需再连
            except urllib.error.HTTPError as e:
                if e.code == 404: return
                if e.code == 409:
                    if stream_backoff.classify_409(stream_backoff.read_http_error_text(e)) == 'archived': return
                    c409 += 1; wait = stream_backoff.next_409_delay(c409)
                    if wait is None: return
                    time.sleep(wait); continue
            except Exception:
                pass
            # 断连（NAT/隧道）暂态重试，事件从 since 补差
            try:
                dropTunnelsFor(self._node())
            except Exception:
                pass
            fails += 1
            time.sleep(min(fails, 10))

    def _handleEvent(self, event):
        kind = event.get('type')
        if kind == 'ready':
            self.agent_info = event.get('agentInfo') or {}
        elif kind == 'result':
            # session/load 历史结果不补交；换手走 create.pendingResults
            if event.get('replay'):
                return
            try:
                self.on_result(event)
            except Exception:
                pass
        elif kind == 'update':
            if event.get('replay'):
                return   # resume 重放的历史，任务卡里已有
            try:
                self.on_update(event.get('update') or {})
            except Exception:
                pass
        elif kind == 'permission_request':
            if event.get('replay'):
                return   # session/load 回放里的旧审批不能成为 live（R4-5a）
            params = {'toolCall': {'title': event.get('title') or '',
                                   'toolCallId': event.get('callId') or '',
                                   'rawInput': event.get('args') or ''},
                      'options': event.get('options') or [], 'paths': event.get('paths') or []}
            requestId = event.get('requestId') or ''
            try:
                optionId = self.on_permission(params, requestId)
            except TypeError:
                optionId = self.on_permission(params)
            try:
                status, data = nodeRequest(
                    self._node(), 'POST',
                    '/api/sessions/%s/permission' % self.node_sid,
                    {'requestId': requestId, 'optionId': optionId or ''},
                    timeout=10)
                if status == 404 and isinstance(data, dict) and data.get('ok') is False:
                    # worker 已不再挂这条请求（重复/重启后的陈旧审批）。它不是
                    # 任务错误，也不是传输故障；忽略即可，别把 404 写进任务 error。
                    log.info('permission decision stale requestId=%s', requestId)
                    return
                if status != 200:
                    raise RuntimeError('HTTP %s: %s'
                                       % (status, data.get('error') or data))
            except Exception as e:
                # 决策丢失会让 node 端权限挂到超时、两端状态分叉——必须留痕
                note = '[agent-nodes] 权限决策提交失败: %s' % e
                self.stderr_lines.append(note)
                try:
                    log.warning('%s requestId=%s', note, requestId)
                except Exception:
                    pass
        elif kind == 'turn_end':
            self._stopReason = event.get('stopReason') or ''
            self._pendingTools = list(event.get('pendingTools') or [])
            self._turnEvent.set()
        elif kind == 'exit':
            err = event.get('stderr') or ''
            if err:
                self.stderr_lines.extend(err.splitlines()[-10:])
            self.exit_code = event.get('code')
            self._turnEvent.set()

    # ---- turns ----
    def prompt(self, text, timeout=None, _reattached=False):
        self._turnEvent.clear()
        self._stopReason = ''
        self._pendingTools = []
        self._cancelAsked = False
        status, data = self.postPrompt(text)
        if status == 409:
            # 节点上旧回合还在跑（重启续接典型形态，调查 §3 形态 A）：
            # 先跟完旧回合再投，不判失败
            return self.promptWhenBusy(text, timeout, _reattached=_reattached)
        if status == 410:
            if _reattached:
                raise RuntimeError(
                    '远端派活失败(410): 自动接续后仍不可用: %s'
                    % (data.get('error') or data))
            # node 空闲回收了进程（R4-5 余项 B）：自动 session/load 接续后
            # 重试本轮，任务不 failed、不向调用方暴露 410
            self._ensureLive()
            if self._stopped():
                return {'stopReason': ''}
            return self.prompt(text, timeout=timeout, _reattached=True)
        if status != 202:
            raise RuntimeError('远端派活失败(%s): %s'
                               % (status, data.get('error') or data))
        return self.awaitTurn(timeout)

    def _ensureLive(self):
        """进程被回收后自动 session/load 接续：新建 node 会话（回放走
        R4-5a 门禁），换用新 sid；旧事件流线程用新 node_sid 自然重连。

        payload 保真：expects/title/model/effort/mcpServers 随重建会话带给
        worker（submit_result 工具/校验链路不断）；fork=False 显式说明这是
        load 当前会话，不产生新的无关 fork 副本（与工作项 A 的 fork 契约
        对齐：接续当前会话只加载，不复制）。"""
        status, data = nodeRequest(
            self._node(), 'POST', '/api/sessions',
            {'cwd': self.cwd, 'mode': self.mode, 'sessionId': self.session_id,
             'model': self.model, 'effort': self.effort,
             'title': getattr(self, 'title', ''),
             'expects': getattr(self, 'expects', ''),
             'mcpServers': getattr(self, 'mcp_servers', None) or [],
             'fork': False},
            timeout=300)
        if status != 200:
            raise RuntimeError('自动接续失败(%s): %s'
                               % (status, data.get('error') or data))
        self.node_sid = data.get('sid') or ''
        self.session_id = data.get('kimiSessionId') or self.session_id
        self.attachSeq = int(data.get('attachSeq') or 0)

    def set_mode(self, mode):
        self.mode = mode
        status, data = nodeRequest(
            self._node(), 'POST', '/api/sessions/%s/mode' % self.node_sid,
            {'mode': mode}, timeout=15)
        if status != 200:
            raise RuntimeError('set_mode 失败(%s): %s'
                               % (status, data.get('error') or data))

    def cancel(self):
        # 置位本地停止标记：续接等待中被 close/cancel 时必须立刻跳出等待
        self._cancelAsked = True
        stillRunning = False
        try:
            nodeRequest(self._node(), 'POST',
                        '/api/sessions/%s/cancel' % self.node_sid,
                        {}, timeout=10)
            # L4：发完 session/cancel 再读一次节点实况（既有 GET
            # /api/sessions/<sid> 的 running 字段，节点协议不改）——重启后
            # 重新接上的会话里这条 cancel 打到同一个 node sid 上，节点侧
            # cancelTurn 照常把 session/cancel 送进 kimi 进程；回合还没
            # 收尾就由调用方如实回报 nodeStillRunning，不假装停了
            status, data = nodeRequest(self._node(), 'GET',
                                       '/api/sessions/%s' % self.node_sid,
                                       None, timeout=10)
            session = (data or {}).get('session') or {}
            stillRunning = bool(session.get('running'))
        except Exception:
            pass
        return stillRunning

    def close(self):
        """只断开事件通道；远端会话进程保持存活以供随时接手。"""
        self._closed = True
        self._turnEvent.set()

    def shutdown(self):
        """用户明确结束任务：让 node 立刻回收 ACP 进程（第二轮反馈 §3）。"""
        sid = self.node_sid
        if not sid:
            return
        try:
            nodeRequest(self._node(), 'DELETE', '/api/sessions/%s' % sid,
                        timeout=10)
        except Exception:
            pass

    @property
    def pid(self):
        return 0

    def poll(self):
        return self.exit_code if self.exit_code is not None else 0


# ---------------------------------------------------------------- 执行点

def remoteClientFactory(task):
    """按任务生成与 KimiAcp 同签名的客户端工厂（cwd 换成远端目录）。"""
    node = task.get('node') or ''
    remoteCwd = task_node.cwdOf(task)
    taskModel = (task.get('model') or task.get('modelEffective') or '')
    taskEffort = str(task.get('effort') or '')
    # model 只在用户显式指定时才有值；空串会让 worker 以节点默认模型启动，
    # 与 modelEffective 记录漂移（2026-11-18 拔尖人才反馈 f5e209a65）
    kimiSessionId = task.get('kimiSessionId') or ''
    kimiSessionFork = bool(task.get('kimiSessionFork', True))

    def factory(cwd, on_update=None, on_permission=None,
                mode='auto', prompt_timeout=0):
        return RemoteAcpClient(cwd=remoteCwd or cwd, on_update=on_update,
                               on_permission=on_permission, mode=mode, prompt_timeout=prompt_timeout,
                               node=node, model=taskModel, effort=taskEffort,
                               kimi_session_id=kimiSessionId,
                               fork=kimiSessionFork,
                               title=task.get('title') or '',
                               on_status=agent_busy.taskStatusEmitter(task))
    return factory


def findFederationMember(name):
    """按 id 或 name 查联邦成员 Deskport（可作任务执行点）。"""
    from modules.tasks_federation import findFederationMember
    return findFederationMember(name)


def executionKind(node):
    """执行点类型：local / agent / federation（任务分派的唯一依据）。"""
    name = str(node or '').strip()
    if task_node.isLocal(name):
        return 'local'
    if task_node.isFederationNode(name):
        return 'federation'
    return 'federation' if findFederationMember(name) is not None else 'agent'


def clientFactoryFor(task):
    """统一客户端选择：非本机→该执行点（agent node 或联邦成员）；
    local→本机 agent node。**没有兜底**：localAgentNodePort=0 时直接报错——
    退回 web 进程内跑会话会让重启 web 打断任务（2026-11-17 教训）。
    """
    nodeName = task_node.of(task)
    taskModel = (task.get('model') or task.get('modelEffective') or '')
    taskEffort = str(task.get('effort') or '')
    # model 只在用户显式指定时才有值；空串会让 worker 以节点默认模型启动，
    # 与 modelEffective 记录漂移（2026-11-18 拔尖人才反馈 f5e209a65）
    if not task_node.isLocal(nodeName):
        parts = task_node.federationNodeParts(nodeName)
        memberName, targetNode = parts if parts is not None else (nodeName, '')
        if parts is not None or findFederationMember(nodeName) is not None:
            from modules.tasks_federation import FederationTaskClient
            firstPrompt = task.get('prompt') or ''

            def fedFactory(cwd, on_update=None, on_permission=None,
                           mode='auto', prompt_timeout=0):
                return FederationTaskClient(
                    cwd=cwd, on_update=on_update,
                    on_permission=on_permission,
                    mode=task.get('mode') or mode,
                    prompt_timeout=prompt_timeout,
                    member=memberName, target_node=targetNode,
                    first_prompt=firstPrompt,
                    model=taskModel, effort=taskEffort,
                    policy=task.get('policy') or {},
                    kimi_session_id=task.get('kimiSessionId') or '',
                    fork=bool(task.get('kimiSessionFork', True)),
                    expects=task.get('expects') or '',
                    on_result=lambda event: task_result.adoptMirrored(task, event))
            return fedFactory
        return remoteClientFactory(task)
    local = config.getLocalAgentNode()
    if local is not None:
        nodeName = local['name']

        def factory(cwd, on_update=None, on_permission=None,
                    mode='auto', prompt_timeout=0):
            return RemoteAcpClient(cwd=cwd,
                                   on_update=on_update,
                                   on_permission=on_permission,
                                   mode=mode, prompt_timeout=prompt_timeout,
                                   node=nodeName, model=taskModel,
                                   effort=taskEffort,
                                   kimi_session_id=task.get('kimiSessionId') or '',
                                   fork=bool(task.get('kimiSessionFork', False)),
                                   title=task.get('title') or '',
                                   on_status=agent_busy.taskStatusEmitter(task))
        return factory

    def missingFactory(*args, **kwargs):
        raise RuntimeError(
            '本机执行点未启用（config localAgentNodePort=0）：local 任务只跑在'
            '本机 agent node 上，不再退回 web 进程内（那会让重启 web 打断任务）')
    return missingFactory


def _sessionThread(task, manifest):
    from modules import tasks_runner
    tasks_runner._sessionThread(task, manifest, clientFactory=clientFactoryFor(task))


task_engines.register('local', task_engines.ThreadRunner(_sessionThread))
task_engines.register('agent', task_engines.ThreadRunner(_sessionThread))
task_engines.register('federation', task_engines.ThreadRunner(_sessionThread))

# ---------------------------------------------------------------- API
# 节点列表与健康检查路由在 modules/tasks_federation.py
# （agent_nodes 与联邦成员统一呈现，agent_nodes 行数预算紧张）。
