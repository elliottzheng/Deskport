# -*- coding: utf-8 -*-
"""联邦任务客户端：把联邦成员 Deskport 的任务模块当作执行点。

AcpClient 契约的第三个实现（KimiAcp=stdio / RemoteAcpClient=node /
FederationTaskClient=联邦成员中枢）。会话编排发生在对端，本实现把对端
任务事件翻译成 ACP update 喂回本机任务卡，把本机审批转发给对端。
"""
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import Blueprint, jsonify, request

import config
from modules import federation_node_health, node_path, task_node

log = logging.getLogger('federation-tasks')

blueprint = Blueprint('federation_tasks', __name__)


@blueprint.route('/api/tasks/nodes')
def nodesList():
    from modules.agent_nodes import cacheNodeInfo, nodeHealth, nodeModelEffortsMap, nodeModelsFor
    withStatus = request.args.get('modelStatus') == '1'
    nodes = []
    def entry(name, via, kind, info=None, member='', transport='pull'):
        models, defaultModel = nodeModelsFor(name, info)
        plat = (node_path.platformEntry(info) if info is not None else node_path.nodePlatform(name))
        efforts = (dict(info.get('modelEfforts') or {}) if info is not None else nodeModelEffortsMap(name))
        lastSeen, online = nodeHealth(name)
        item = {'name': name, 'via': via, 'kind': kind,
                'models': models, 'defaultModel': defaultModel,
                'online': online, 'lastSeen': lastSeen,
                'modelSelectable': bool(models or defaultModel),
                'modelEfforts': efforts,
                'os': plat['os'], 'shells': plat['shells'],
                'cwdRoots': plat['cwdRoots']}
        if plat['defaultCwd']:
            item['defaultCwd'] = plat['defaultCwd']
        if kind == 'federation':
            item['capabilities'] = (['exec', 'task', 'task.create'] if transport == 'ws'
                                    else ['exec', 'sftp:ro', 'sessions'])
            item['hint'] = ('WS 联邦成员：反向通道 exec/完整任务节点（sftp/sessions 未开放）'
                            if transport == 'ws' else
                            '联邦成员：智能体面只读代理 exec/sftp list,get/kimi-sessions（写操作一期未开放）')
        elif kind == 'federation-agent':
            item['member'] = member
            item['capabilities'] = ['task', 'health', 'exec']
            item['hint'] = ('联邦成员 %s 内的 agent node；支持派任务、健康探测与直接 exec，'
                            'sftp/kimi-sessions 请使用成员本机节点' % member)
        if withStatus:
            from modules.model_availability import nodeModelStatus
            item.update(nodeModelStatus(name))
        nodes.append(item)

    for n in config.getAgentNodes():
        entry(n['name'], n['via'], 'agent')
    local = config.getLocalAgentNode()
    entry(local['name'] if local is not None else 'local', '', 'local')
    for member in config.getRemotes():
        listing = {'nodes': []}
        try:
            status, listing = federation_node_health.fetchMemberNodes(
                member, _memberCall, timeout=federation_node_health.MEMBER_NODES_TIMEOUT,
                withStatus=withStatus)
        except Exception:
            status = 502
        localInfo = federation_node_health.localNode(listing)
        if localInfo is not None:
            cacheNodeInfo(member['name'], localInfo)
        entry(member['name'], 'federation', 'federation', localInfo,
              transport=member.get('transport') or 'pull')
        if status != 200:
            continue
        for info in federation_node_health.memberAgentNodes(listing):
            name = task_node.federationNodeName(member['name'], info['name'])
            cacheNodeInfo(name, info)
            entry(name, 'federation', 'federation-agent', info, member['name'])
    return jsonify({'nodes': nodes, 'modelProbeTimeoutSec': config.getModelProbeTimeoutSec()})

@blueprint.route('/api/tasks/nodes/<path:name>/probe', methods=['POST'])
def nodeProbe(name):
    """手动触发模型探测；timeout 可覆盖本次超时，响应回显生效值。
    全量状态随后从 /api/tasks/nodes?modelStatus=1 读取。
    """
    from modules.model_availability import probeNodeModels
    data = request.get_json(force=True, silent=True) or {}
    models = data.get('models')
    if models is not None and (not isinstance(models, list) or len(models) > 200
                               or any(not isinstance(m, str) for m in models)):
        return jsonify({'error': 'models 必须是字符串数组且不超过 200 项'}), 400
    timeoutSec = data.get('timeout')
    if timeoutSec is not None:
        try:
            timeoutSec = config.normalizeModelProbeTimeoutSec(timeoutSec)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
    status, payload = probeNodeModels(name, models, timeoutSec=timeoutSec)
    payload = payload or {}
    effectiveTimeout = (timeoutSec or payload.get('timeoutSec')
                        or config.getModelProbeTimeoutSec())
    if task_node.isFederationNode(name):
        if 200 <= status < 300:
            payload['timeoutSec'] = int(effectiveTimeout)
        return jsonify(payload), status
    return jsonify({'node': name, 'queued': int(payload.get('queued') or 0),
                    'models': payload.get('models') or [],
                    'timeoutSec': int(effectiveTimeout)}), status

@blueprint.route('/api/tasks/nodes/<path:name>/health')
def nodeHealth(name):
    if task_node.isFederationNode(name):
        member, info, error, code = resolveFederationNode(name)
        if error:
            return jsonify(error), code
        path = '/api/tasks/nodes/%s/health' % urllib.parse.quote(info['name'], safe='')
        try:
            status, data = _memberCall(member, 'GET', path, timeout=8)
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)[:200]}), 502
        if status != 200:
            return jsonify({'ok': False, 'error': '成员节点健康接口 HTTP %s' % status}), status
        return jsonify(data), status
    if findNode(name) is not None:
        return _agentNodeHealth(name)
    member = findFederationMember(name)
    if member is None:
        return jsonify({'error': '节点不存在'}), 404
    try:
        status, data = federation_node_health.fetchLocalHealth(member, _memberCall)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)[:200]})
    return jsonify(data), status

def findNode(name):
    from modules.agent_nodes import findNode
    return findNode(name)

def _agentNodeHealth(name):
    from modules.agent_nodes import findNode, nodeRequest
    try:
        status, data = nodeRequest(findNode(name), 'GET', '/health', timeout=8)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)[:200]})
    if status != 200:
        return jsonify({'ok': False, 'error': 'HTTP %s' % status})
    data.pop('ok', None)
    data['ok'] = True
    return jsonify(data)

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def findFederationMember(name):
    """按 id 或 name 查联邦成员；返回 config.getRemotes() 条目或 None。"""
    wanted = str(name or '').strip()
    if not wanted:
        return None
    import config as _config
    for item in _config.getRemotes():
        if item['id'] == wanted or item['name'] == wanted:
            return item
    return None

def _nodeHints(member=None, listing=None):
    from modules.agent_nodes import knownNodeNames
    names = knownNodeNames()
    local = config.getLocalAgentNode()
    names.append(local['name'] if local is not None else task_node.LOCAL)
    names += [m['name'] for m in config.getRemotes()]
    if member is not None and listing is not None:
        names += [task_node.federationNodeName(member['name'], n['name'])
                  for n in federation_node_health.memberAgentNodes(listing)]
    return list(dict.fromkeys(n for n in names if n))

def resolveFederationNode(name, timeout=federation_node_health.MEMBER_NODES_TIMEOUT,
                         withStatus=False):
    """校验复合执行点并返回 (member, nodeInfo, errorPayload, status)。"""
    parts = task_node.federationNodeParts(name)
    if parts is None:
        return None, None, {'error': '节点不是复合名'}, 400
    member = findFederationMember(parts[0])
    if member is None:
        return None, None, {'error': '联邦成员不存在: %s' % parts[0],
                            'nodes': _nodeHints()}, 404
    try:
        status, listing = federation_node_health.fetchMemberNodes(
            member, _memberCall, timeout=timeout, withStatus=withStatus)
    except Exception as e:
        return None, None, {'ok': False, 'error': '联邦成员 %s 不可达: %s'
                            % (member['name'], str(e)[:200])}, 502
    if status != 200:
        return None, None, {'ok': False, 'error': '联邦成员 %s 执行点列表 HTTP %s'
                            % (member['name'], status)}, 502
    info = federation_node_health.memberAgentNode(listing, parts[1])
    if info is None:
        return None, None, {'error': '成员内节点不存在: %s/%s' % (member['name'], parts[1]),
                            'member': member['name'],
                            'nodes': _nodeHints(member, listing)}, 404
    from modules.agent_nodes import cacheNodeInfo
    cacheNodeInfo(task_node.federationNodeName(member['name'], info['name']), info)
    return member, info, None, 200

def _memberCall(member, method, path, payload=None, timeout=20):
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8') \
        if payload is not None else None
    req = urllib.request.Request(member['base'] + path, data=data,
                                 method=method)
    req.add_header('X-Deskport-Token', member.get('token') or '')
    req.add_header('Content-Type', 'application/json')
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode('utf-8', 'replace'))
        except ValueError:
            return e.code, {}

class FederationTaskClient:
    """对端任务 REST → AcpClient 契约的代理适配器。"""

    def __init__(self, cwd, on_update=None, on_permission=None,
                 mode='auto', prompt_timeout=1800, member='', first_prompt='',
                 model='', effort='', policy=None, kimi_session_id='', fork=True,
                 expects='', on_result=None, target_node=''):
        self.cwd = cwd                      # 不跨机；对端 workspace 自管
        self.on_update = on_update or (lambda update: None)
        self.on_permission = on_permission or (lambda params, rid: '')
        self.on_result = on_result          # 批次 G1：对端 result 事件照搬（见 _mirror）
        self.mode = mode
        self.model = str(model or '').strip()
        self.effort = str(effort or '').strip()
        self.policy = policy if isinstance(policy, dict) else {}
        self.kimi_session_id = str(kimi_session_id or '').strip()
        self.fork = bool(fork)
        self.expects = str(expects or '')   # 批次 G1：结构化结果要求透传对端
        self.prompt_timeout = prompt_timeout
        self.member = member
        self.target_node = str(target_node or '').strip()
        self.first_prompt = first_prompt
        self.bid = ''                       # 对端任务 id
        self.stderr_lines = []
        self.exit_code = None
        self._after = 0
        self._turnEvent = threading.Event()
        self._stopReason = ''
        self._failError = ''
        self._firstPending = True
        self._closed = False

    def _member(self):
        member = findFederationMember(self.member)
        if member is None:
            raise RuntimeError('联邦成员不存在: %s' % self.member)
        return member

    def _call(self, method, path, payload=None, timeout=20):
        member = self._member()
        if member.get('transport') == 'ws':
            return self._callWs(member, method, path, payload, timeout)
        return _memberCall(member, method, path, payload, timeout)

    def _callWs(self, member, method, path, payload, timeout):
        """纯 NAT 成员: 任务 REST 封进 task.call 帧经 registry 下发,
        事件镜像/审批/续聊语义与 HTTP 路径一致。"""
        from modules.federation_ws import registry
        result = registry().call(
            member['id'], 'task.call',
            {'method': method, 'path': path, 'body': payload},
            actor='hub-owner', capability='tasks',
            need='read' if str(method).upper() == 'GET' else 'write',
            timeout=max(timeout, 30))
        if not isinstance(result, dict) or 'status' not in result:
            return 502, {'error': (result or {}).get('error') or 'WS 成员无响应'}
        return int(result['status']), result.get('body') or {}

    def start(self, session_id=None):
        if session_id:
            self.bid = session_id
            self._firstPending = False
            status, data = self._call('GET', '/api/tasks/%s?events=1' % self.bid,
                                      timeout=20)
            if status != 200:
                raise RuntimeError('联邦任务不存在(%s): %s'
                                   % (self.bid, data.get('error') or data))
            self._after = max((e.get('seq', 0)
                               for e in data.get('events') or []), default=0)
        else:
            payload = {'prompt': self.first_prompt, 'mode': self.mode,
                       'model': self.model, 'effort': self.effort,
                       'policy': self.policy,
                       'kimiSessionId': self.kimi_session_id,
                       'fork': self.fork, 'expects': self.expects}
            if self.target_node:
                payload['node'] = self.target_node
            status, data = self._call('POST', '/api/tasks', payload, timeout=120)
            if status != 202:
                raise RuntimeError('联邦任务创建失败(%s): %s'
                                   % (status, data.get('error') or data))
            self.bid = data['task']['id']
        threading.Thread(target=self._mirrorLoop, daemon=True).start()
        return self.bid

    def _mirrorLoop(self):
        fails, idle = 0, 0.2
        while not self._closed:
            try:
                status, data = self._call(
                    'GET', '/api/tasks/%s/events?after=%d' % (self.bid, self._after),
                    timeout=15)
                if status == 404:
                    time.sleep(10); continue
                if status != 200:
                    raise RuntimeError('events %s' % status)
                fails, peerStatus = 0, data.get('status') or ''
                events = data.get('events') or []
                for event in events:
                    self._after = max(self._after, event.get('seq', 0))
                    self._mirror(event)
                if peerStatus in ('waiting', 'paused', 'failed', 'closed',
                                  'cancelled', 'interrupted'):
                    self._onPeerSettled(peerStatus)
                # 无事件退避 (P0-3): events 即时返回, 不睡即忙轮询成员
                # (WS 每轮占一条 task.call); 有事件重置, 空闲 0.2→2s
                idle = 0.2 if events else (time.sleep(idle) or min(idle * 2, 2.0))
            except Exception as e:
                fails += 1
                log.warning('镜像断连(%d): %s', fails, e)
                time.sleep(min(fails, 10))

    def _onPeerSettled(self, peerStatus):
        """对端回合落定 → 解除本端 prompt 阻塞。"""
        mapping = {'waiting': 'end_turn', 'paused': 'end_turn',
                   'failed': 'error', 'interrupted': 'error',
                   'closed': 'cancelled', 'cancelled': 'cancelled'}
        self._stopReason = mapping.get(peerStatus, peerStatus)
        task = self._snapshot()
        if peerStatus in ('failed', 'interrupted'):
            self._failError = task.get('error') or '对端任务失败'
        if peerStatus in ('closed', 'cancelled'):
            self.exit_code = 0
        self._turnEvent.set()

    def _snapshot(self):
        try:
            status, data = self._call('GET', '/api/tasks/%s' % self.bid,
                                      timeout=10)
            if status == 200:
                return data.get('task') or {}
        except Exception:
            pass
        return {}

    def _mirror(self, event):
        kind = event.get('type')
        if kind == 'result':
            if self.on_result:
                try:
                    self.on_result(event)
                except Exception as e:
                    log.warning('on_result 异常: %s', e)
            return
        update = None
        if kind == 'assistant':
            update = {'sessionUpdate': 'agent_message_chunk',
                      'content': {'type': 'text', 'text': event.get('text') or ''}}
        elif kind == 'tool':
            update = {'sessionUpdate': 'tool_call',
                      'toolCallId': event.get('callId') or '',
                      'title': event.get('name') or 'tool',
                      'kind': 'execute', 'status': event.get('status') or '',
                      'rawInput': event.get('args') or ''}
        elif kind == 'tool_result':
            update = {'sessionUpdate': 'tool_call_update',
                      'toolCallId': event.get('callId') or '',
                      'status': 'completed',
                      'content': {'type': 'text', 'text': event.get('text') or ''},
                      'rawOutput': event.get('text') or ''}
        elif kind == 'plan':
            entries = [{'status': 'pending', 'content': line}
                       for line in (event.get('text') or '').splitlines()
                       if line.strip()]
            update = {'sessionUpdate': 'plan', 'entries': entries}
        elif kind == 'permission_request':
            params = {'toolCall': {'title': event.get('title') or '',
                                   'toolCallId': event.get('callId') or '',
                                   'rawInput': event.get('args') or ''},
                      'options': event.get('options') or [],
                      'paths': event.get('paths') or []}
            requestId = event.get('requestId') or ''
            try:
                optionId = self.on_permission(params, requestId)
            except TypeError:
                optionId = self.on_permission(params)
            payload = {'requestId': requestId,
                       'optionId': optionId or '', 'deny': not optionId}
            try:
                status, data = self._call(
                    'POST', '/api/tasks/%s/permission' % self.bid,
                    payload, timeout=15)
                if status != 200:
                    raise RuntimeError('HTTP %s: %s'
                                       % (status, data.get('error') or data))
            except Exception as e:
                note = '[federation] 权限决策转发失败: %s' % e
                self.stderr_lines.append(note)
                log.warning('%s requestId=%s', note, requestId)
            return
        if update is not None:
            try:
                self.on_update(update)
            except Exception as e:
                log.warning('on_update 异常: %s', e)

    def prompt(self, text, timeout=None):
        self._turnEvent.clear()
        self._stopReason = ''
        self._failError = ''
        if self._firstPending:
            self._firstPending = False   # 首轮已随建任务发给对端，只等结果
        else:
            status, data = self._call(
                'POST', '/api/tasks/%s/message' % self.bid, {'text': text},
                timeout=30)
            if status not in (200, 202):
                raise RuntimeError('联邦续聊失败(%s): %s'
                                   % (status, data.get('error') or data))
        wait = timeout or self.prompt_timeout or None
        if wait == 0:
            wait = None
        if not self._turnEvent.wait(wait):
            raise RuntimeError('联邦回合超时')
        if self._failError:
            raise RuntimeError(self._failError)
        return {'stopReason': self._stopReason or 'end_turn'}

    def set_mode(self, mode):
        self.mode = mode
        status, data = self._call('POST', '/api/tasks/%s/mode' % self.bid,
                                  {'mode': mode}, timeout=15)
        if status != 200:
            raise RuntimeError('set_mode 失败(%s): %s'
                               % (status, data.get('error') or data))

    def set_policy(self, policy):
        """审批边界更新转发对端（R4-1/R4-2）：对端以其文件系统语义重校验。"""
        status, data = self._call('POST', '/api/tasks/%s/policy' % self.bid,
                                  {'policy': policy}, timeout=15)
        if status != 200:
            raise RuntimeError('set_policy 失败(%s): %s'
                               % (status, data.get('error') or data))

    def cancel(self):
        try:
            self._call('POST', '/api/tasks/%s/cancel' % self.bid, {},
                       timeout=10)
        except Exception:
            pass

    def close(self):
        """只断开镜像；对端任务继续由对端中枢托管。"""
        self._closed = True
        self._turnEvent.set()

    def shutdown(self):
        """用户明确结束任务：通知对端一并结束（对端自行回收其会话）。"""
        try:
            self._call('POST', '/api/tasks/%s/close' % self.bid, {}, timeout=15)
        except Exception:
            pass

    @property
    def pid(self):
        return 0

    def poll(self):
        return self.exit_code if self.exit_code is not None else 0
