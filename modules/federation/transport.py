# -*- coding: utf-8 -*-
"""联邦传输抽象 (Gemini P2-1): pull(HTTP)/ws(反向通道) 统一 call 接口。

调用方 (tasks_federation._memberCall、federation_node_health.memberCall、
agent_federation._relay) 只认 FederationTransport.call / frame_call,
不再各自判 transport 分叉:
  - call(member, method, path, payload, timeout) -> (status, body dict)
    REST 语义: pull 直打成员 base; ws 封 task.call 帧 (GET nodes 先吃
    hello/nodes.report 上报缓存, 不占通道)。
  - frame_call(member, frame_type, payload, actor, ...) -> result dict
    WS 原生指令 (exec.run/task.create/update.offer 等); pull 成员无此
    通道, 返回 {'error': ..., 'code': 502} 由调用方转述。
成员条目形状同 config.getRemotes(): {id, name, transport, base, token}。
http_call / registry 可注入 (测试与既有 monkeypatch 接缝)。
"""
import json
import secrets
import urllib.error
import urllib.request

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_member_call(member, method, path, payload=None, timeout=20):
    """pull 成员 HTTP 直连 (不吃环境代理); 返回 (status, body dict)。"""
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


class FederationTransport:
    """统一传输接口; 子类实现 call, frame_call 缺省不支持。"""

    name = 'base'

    def call(self, member, method, path, payload=None, timeout=20):
        raise NotImplementedError

    def frame_call(self, member, frame_type, payload, actor,
                   capability=None, need='read', timeout=30):
        return {'error': '%s 成员不支持 WS 指令 %s' % (self.name, frame_type),
                'code': 502}


class PullTransport(FederationTransport):
    name = 'pull'

    def __init__(self, http_call=None):
        self._http_call = http_call or http_member_call

    def call(self, member, method, path, payload=None, timeout=20):
        return self._http_call(member, method, path, payload, timeout)


class WsTransport(FederationTransport):
    name = 'ws'

    def __init__(self, registry=None):
        self._registry = registry     # None = 进程单例 (请求期取)

    def _reg(self):
        if self._registry is not None:
            return self._registry
        from modules.federation.ws_hub import registry
        return registry()

    def frame_call(self, member, frame_type, payload, actor,
                   capability=None, need='read', timeout=30):
        result = self._reg().call(member['id'], frame_type, payload or {},
                                  actor, capability=capability, need=need,
                                  timeout=timeout)
        return result if isinstance(result, dict) \
            else {'error': '成员响应格式异常', 'code': 502}

    def call(self, member, method, path, payload=None, timeout=20):
        if str(method).upper() == 'GET' \
                and path.split('?')[0] == '/api/tasks/nodes':
            from modules.federation import report as federation_report
            nodes = federation_report.cached_nodes(member['id'])
            if nodes is not None:
                return 200, {'nodes': nodes}
        if str(method).upper() == 'POST' and path.split('?')[0] == '/api/tasks':
            # 普通建任务统一走 task.create (Dot WS-1): 离线才能入队。
            # 预分配远端 task id, queued 时调用方先拿到 id, 成员重连
            # 建卡用同一 id (重发幂等), 事件镜像随后自然绑定。
            body = dict(payload or {})
            task_id = str(body.get('requestedTaskId') or '') or secrets.token_hex(6)
            body['requestedTaskId'] = task_id
            result = self.frame_call(member, 'task.create', body,
                actor='hub-owner', capability='tasks', need='write',
                timeout=timeout)
            if result.get('queued'):
                return 202, {'queued': True, 'code': 'offline_queued',
                             'queueId': result.get('id'),
                             'task': {'id': task_id, 'status': 'queued',
                                      'offlineQueued': True}}
            status = int(result.pop('status', 202) or 202)
            if result.get('error') and status < 400:
                status = int(result.get('code') or 502) \
                    if str(result.get('code')).isdigit() else 502
            return status, result
        result = self.frame_call(
            member, 'task.call',
            {'method': method, 'path': path, 'body': payload},
            actor='hub-owner', capability='tasks',
            need='read' if str(method).upper() == 'GET' else 'write',
            timeout=timeout)
        if 'status' not in result:
            return 502, {'error': result.get('error') or 'WS 成员无响应'}
        return int(result['status']), result.get('body') or {}


def transport_name(member):
    """成员条目 (或 transport 字符串) -> 'ws'/'pull'; 缺省 pull。
    全仓判传输种类只走这里, 不再散写 == 'ws' 分叉 (终审非阻断项)。"""
    value = member.get('transport') if isinstance(member, dict) else member
    return 'ws' if value == 'ws' else 'pull'


def is_ws(member):
    return transport_name(member) == 'ws'


def transport_for(member, http_call=None, registry=None):
    """按成员 transport 选实现; 缺省 pull (旧成员条目无 transport)。"""
    if is_ws(member):
        return WsTransport(registry)
    return PullTransport(http_call)


def member_call(member, method, path, payload=None, timeout=20,
                http_call=None, registry=None):
    """统一分发口: 等价 transport_for(member).call(...), 旧签名兼容。"""
    return transport_for(member, http_call, registry).call(
        member, method, path, payload, timeout)
