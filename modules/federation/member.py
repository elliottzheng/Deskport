# -*- coding: utf-8 -*-
"""联邦 WS 成员侧指令 handler: Hub 经 WS 下发的 task.create / exec.run
在本机执行。scope 复核在 federation_client.handle_frame 已做, 这里只执行。"""
import base64
import posixpath
import subprocess
from urllib.parse import unquote

import auth
from modules import events
from modules.fsutil import decodeShellOut


def _task_create(payload, actor, app=None):
    from modules.tasks_api import createTaskResponse
    allowed = ('title', 'prompt', 'cwd', 'model', 'mode', 'effort',
               'kimiSessionId', 'policy', 'expects', 'fork', 'node',
               'requestedTaskId')
    data = {k: v for k, v in (payload or {}).items() if k in allowed}
    data['source'] = 'federation-ws:%s' % actor
    requested = str(data.pop('requestedTaskId', '') or '')
    if app is not None:
        # 成员线程无 Flask context (P0-4): 受控 app context 内建任务
        with app.app_context():
            from flask import g
            g.agentTokenName = '联邦:ws:%s' % actor
            body, code = createTaskResponse(data, requested_task_id=requested)
    else:
        body, code = createTaskResponse(data, requested_task_id=requested)
    events.log('federation.ws.task', actor, 'ok' if code < 300 else 'fail',
               'task.create -> %s' % code, '')
    return dict(body, status=code)


def _exec_run(payload, actor):
    payload = payload or {}
    command = str(payload.get('command') or '')
    if not command:
        return {'error': '缺少 command', 'code': 400}
    try:
        timeout = min(max(int(payload.get('timeoutSec') or 60), 1), 3600)
    except (TypeError, ValueError):
        return {'error': 'timeoutSec 必须是数字', 'code': 400}
    node_name = str(payload.get('node') or 'local')
    if node_name != 'local':  # 复合子节点(如 codexmu): 转成员内 agent node
        import config
        from modules.agent_nodes import nodeRequest
        node = next((n for n in config.getAgentNodes()
                     if n.get('name') == node_name), None)
        if node is None:
            return {'error': '节点不存在: %s' % node_name, 'code': 404}
        try:
            status, body = nodeRequest(
                node, 'POST', '/api/exec',
                {'command': command, 'cwd': str(payload.get('cwd') or ''),
                 'timeoutSec': timeout}, timeout=timeout + 5, retry=False)
        except Exception as exc:
            return {'error': '节点 %s 请求失败: %s' % (node_name, exc),
                    'code': 502}
        return dict(body or {}, status=status)
    try:
        proc = subprocess.run(command, shell=True, capture_output=True,
                              timeout=timeout, cwd=payload.get('cwd') or None)
        out, err = decodeShellOut(proc.stdout), decodeShellOut(proc.stderr)
        return {'exit': proc.returncode, 'out': out[-20000:],
                'err': err[-20000:], 'timedOut': False, 'reason': '',
                'pid': None, 'truncated': len(out) > 20000 or len(err) > 20000}
    except subprocess.TimeoutExpired as exc:
        return {'exit': None, 'out': decodeShellOut(exc.stdout or b''),
                'err': decodeShellOut(exc.stderr or b''), 'timedOut': True,
                'reason': 'exec 超时 (%ds)' % timeout, 'pid': None,
                'truncated': False}
    except OSError as exc:
        return {'error': 'exec 失败: %s' % exc, 'code': 500}


def _update_offer(payload, actor):
    from modules import update_notes
    from modules.federation.ws import load_identity
    hub = load_identity().get('hubBase') or ''
    return update_notes.receive_offer(payload or {}, hub)


def _normalize_task_path(raw):
    """task.call 路径白名单 (Gemini P0-1): 只放行规范化后仍在
    /api/tasks[/...] 内的路径, 其余一律 None (调用方回 400)。

    拒: 非字符串/超长、反斜杠、控制字符与空格、# 片段、空段 (// 与
    尾斜杠)、. / .. 段 (含 %2e%2e、双重编码 %252e 等解码后现形)、
    编码斜杠 %2f 造新段、/api/tasksfoo 这类前缀冒充。query 原样保留
    (同样过反斜杠/控制字符检查)。"""
    if not isinstance(raw, str) or not raw or len(raw) > 2048:
        return None
    if '\\' in raw or '#' in raw or ' ' in raw or any(
            ord(c) < 0x20 or ord(c) == 0x7f for c in raw):
        return None
    path, sep, query = raw.partition('?')
    decoded = path
    for _ in range(3):              # 多重百分号编码解到底再判定
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if '\\' in decoded or any(ord(c) < 0x20 or ord(c) == 0x7f
                              for c in decoded):
        return None
    segments = path.split('/')
    if segments[:3] != ['', 'api', 'tasks']:
        return None
    if any(seg in ('', '.', '..') for seg in segments[3:]):
        return None
    decoded_segments = decoded.split('/')
    if len(decoded_segments) != len(segments) or any(
            seg in ('.', '..') for seg in decoded_segments):
        return None
    normalized = posixpath.normpath(path)
    if normalized != '/api/tasks' and not normalized.startswith('/api/tasks/'):
        return None
    return normalized + (sep + query if sep else '')


def _task_call(payload, actor, app=None):
    """WS 任务协议: Hub 把任务 REST 调用封进 task.call, 成员内部 dispatch
    (事件镜像/状态/审批/续聊/取消/关闭/模式/策略全走既有路由语义)。

    身份走受控内部联邦身份 (auth.internalFederationHeaders): 不伪造主人
    会话, authGuard 只对 /api/tasks* 放行且 actor 进审计
    (g.agentTokenName=联邦:ws:<actor>, 与拉取联邦同口径)。"""
    payload = payload or {}
    method = str(payload.get('method') or 'GET').upper()
    path = _normalize_task_path(payload.get('path'))
    if method not in ('GET', 'POST') or path is None:
        return {'status': 400, 'body': {'error': 'task.call 只允许 /api/tasks*'}}
    if app is None:
        return {'status': 500, 'body': {'error': '成员 app 未注入'}}
    with app.test_client() as client:
        resp = client.open(path, method=method, json=payload.get('body'),
                           headers=auth.internalFederationHeaders(actor))
    try:
        body = resp.get_json() or {}
    except Exception:
        body = {'raw': resp.get_data(as_text=True)[:500]}
    if method != 'GET' or resp.status_code >= 400:
        events.log('federation.ws.task', actor,
                   'ok' if resp.status_code < 300 else 'fail',
                   'task.call %s %s -> %s' % (method, path.split('?')[0],
                                              resp.status_code), '')
    return {'status': resp.status_code, 'body': body}


_FILE_CALL_PATHS = ('/api/files', '/api/files/read', '/api/files/search',
                    '/api/files/download', '/api/files/thumb')
_FILE_CALL_MAX = 32 * 1024 * 1024

def _file_call(payload, actor, app=None):
    """WS 文件只读协议: Hub 把文件页 GET 封进 file.call, 成员内部
    dispatch 既有路由 (files_federation 成员模式白名单再拦一层)。
    二进制 (download/thumb) base64 回传, 上限 32MB。"""
    payload = payload or {}
    raw = str(payload.get('path') or '')
    path, sep, query = raw.partition('?')
    if path not in _FILE_CALL_PATHS or '\\' in raw or '#' in raw:
        return {'status': 400, 'body': {'error': 'file.call 只允许文件只读端点'}}
    if app is None:
        return {'status': 500, 'body': {'error': '成员 app 未注入'}}
    with app.test_client() as client:
        resp = client.open(raw, method='GET',
                           headers=auth.internalFederationHeaders(actor))
    ctype = resp.headers.get('Content-Type') or ''
    if 'json' in ctype:
        try:
            body = resp.get_json() or {}
        except Exception:
            body = {'raw': resp.get_data(as_text=True)[:500]}
        return {'status': resp.status_code, 'body': body}
    data = resp.get_data()
    if len(data) > _FILE_CALL_MAX:
        return {'status': 413, 'body': {'error': '文件过大, WS 通道上限 32MB'}}
    return {'status': resp.status_code, 'contentType': ctype,
            'bodyB64': base64.b64encode(data).decode('ascii')}


def handlers(app=None):
    return {'task.create': lambda p, a: _task_create(p, a, app=app),
            'task.call': lambda p, a: _task_call(p, a, app=app),
            'file.call': lambda p, a: _file_call(p, a, app=app),
            'update.offer': _update_offer,
            'exec.run': _exec_run}
