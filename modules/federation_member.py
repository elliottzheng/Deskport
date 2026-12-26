# -*- coding: utf-8 -*-
"""联邦 WS 成员侧指令 handler: Hub 经 WS 下发的 task.create / exec.run
在本机执行。scope 复核在 federation_client.handle_frame 已做, 这里只执行。"""
import subprocess

from modules import events
from modules.fsutil import decodeShellOut


def _task_create(payload, actor, app=None):
    from modules.tasks_api import createTaskResponse
    allowed = ('title', 'prompt', 'cwd', 'model', 'mode', 'effort',
               'kimiSessionId', 'policy', 'expects', 'fork', 'node')
    data = {k: v for k, v in (payload or {}).items() if k in allowed}
    data['source'] = 'federation-ws:%s' % actor
    if app is not None:
        # 成员线程无 Flask context (P0-4): 受控 app context 内建任务
        with app.app_context():
            body, code = createTaskResponse(data)
    else:
        body, code = createTaskResponse(data)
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
    from modules.federation_ws import load_identity
    hub = load_identity().get('hubBase') or ''
    return update_notes.receive_offer(payload or {}, hub)


def _task_call(payload, actor, app=None):
    """WS 任务协议: Hub 把任务 REST 调用封进 task.call, 成员内部 dispatch
    (事件镜像/状态/审批/续聊/取消/关闭/模式/策略全走既有路由语义)。"""
    payload = payload or {}
    method = str(payload.get('method') or 'GET').upper()
    path = str(payload.get('path') or '')
    if method not in ('GET', 'POST') or not path.startswith('/api/tasks'):
        return {'status': 400, 'body': {'error': 'task.call 只允许 /api/tasks*'}}
    if app is None:
        return {'status': 500, 'body': {'error': '成员 app 未注入'}}
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['authenticated'] = True
        resp = client.open(path, method=method,
                           json=payload.get('body'))
    try:
        body = resp.get_json() or {}
    except Exception:
        body = {'raw': resp.get_data(as_text=True)[:500]}
    return {'status': resp.status_code, 'body': body}


def handlers(app=None):
    return {'task.create': lambda p, a: _task_create(p, a, app=app),
            'task.call': lambda p, a: _task_call(p, a, app=app),
            'update.offer': _update_offer,
            'exec.run': _exec_run}
