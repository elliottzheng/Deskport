#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deskport CLI: deskport login <url> 多实例 profile (~/.deskport/config.json
600, 按实例 ID 认领, token 隔离)。exec 参数边界: pwsh/powershell/cmd 用
list2cmdline, 其余 shlex.join; shell 未知按 POSIX, Windows 目标请带 --shell。"""
import argparse
import json
import re, shlex, subprocess, urllib.error
import os
import sys
import time
import base64, hashlib, urllib.parse, urllib.request, uuid

CONFIG = os.path.expanduser('~/.deskport/config.json')

def load_config():
    try:
        with open(CONFIG, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {'default': '', 'profiles': {}}

def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    tmp = CONFIG + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG)

def call(base, path, token='', body=None, timeout=30, method=None, timeout_exit=None):
    req = urllib.request.Request( base.rstrip('/') + path,
        data=json.dumps(body).encode() if body is not None else None, headers={'Content-Type': 'application/json',
                 **({'X-Agent-Token': token} if token else {})}, method=method or ('POST' if body is not None else 'GET'))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        detail = ''
        try:
            detail = json.loads(e.read().decode('utf-8')).get('error') or ''
        except Exception:
            pass
        sys.exit('错误: HTTP %s %s' % (e.code, detail or e.reason))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        if timeout_exit and isinstance(getattr(e, 'reason', e), TimeoutError):
            print('错误: 请求超时', file=sys.stderr); sys.exit(timeout_exit)
        sys.exit('错误: 连接失败 %s' % getattr(e, 'reason', e))

def profile(cfg, name=''):
    name = name or os.environ.get('DESKPORT_PROFILE') or cfg.get('default')
    prof = (cfg.get('profiles') or {}).get(name or '')
    if not prof:
        sys.exit('没有 profile %r, 先 deskport login <url>' % name)
    return name, prof

def cmd_login(args):
    base = args.url.rstrip('/')
    if args.token:
        result = {'token': args.token, 'name': args.name, 'instanceId': '', 'instanceName': ''}
    else:
        start = call(base, '/api/agent/cli/login/start', body={'name': args.name})
        print('请打开链接确认登录 (短码 %s):\n%s%s'
              % (start['shortCode'], base, start['loginPath']))
        deadline = time.time() + start['expiresInSec']
        result = None
        while time.time() < deadline:
            time.sleep(2)
            poll = call(base, '/api/agent/cli/login/poll', body={'code': start['code']})
            if poll.get('status') == 'confirmed':
                result = poll
                break
        if not result:
            sys.exit('登录链接已过期, 重新 deskport login')
    cfg = load_config()
    profiles = cfg.setdefault('profiles', {})
    # 同实例认领: instanceId 相同只更新 URL/token
    name = args.profile or result.get('instanceId') or args.name
    for key, prof in profiles.items():
        if result.get('instanceId') and prof.get('instanceId') == result['instanceId']:
            name = key
            break
    profiles[name] = {'url': base, 'token': result['token'], 'lead': result.get('lead') or '',
                      'instanceId': result.get('instanceId') or '', 'instanceName': result.get('instanceName') or '',
                      'node': profiles.get(name, {}).get('node', 'local'),
                      'cwd': profiles.get(name, {}).get('cwd', '')}
    cfg['default'] = cfg.get('default') or name
    save_config(cfg)
    print('已登录 %s -> profile %s (默认 %s)' % (base, name, cfg['default']))

def _out(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))

def _summary(cmd, result):
    """nodes/task-list/wi-list 摘要表格; 结构不符回退 JSON。"""
    tables = {
        'nodes': ('nodes', '%-18s %-8s %-8s %s', ('节点', '在线', '系统', '默认目录'),
                  lambda n: (n.get('name'), n.get('online'), n.get('os') or '', n.get('defaultCwd') or '')),
        'task-list': ('tasks', '%-14s %-10s %-14s %s', ('任务', '状态', '节点', '标题'),
                      lambda t: (t.get('id'), t.get('status'), t.get('node') or '', t.get('title') or '')),
        'wi-list': ('workItems', '%-14s %-12s %s', ('工作项', '状态', '标题'),
                    lambda w: (w.get('id'), w.get('state') or w.get('status'), w.get('title') or ''))}
    try:
        key, fmt, head, row = tables[cmd]
        print(fmt % head)
        for item in result.get(key) or []:
            print(fmt % row(item))
    except Exception:
        _out(result)

def _task_watch(args, base, token):
    deny = re.compile(args.deny, re.I)
    seen, last = set(), {}
    start = time.time()
    while time.time() - start < args.max_hours * 3600:
        alive = False
        for tid in args.task_ids:
            try:
                task = (call(base, '/api/tasks/%s' % tid, token) or {}).get('task') or {}
            except SystemExit:
                print('[%s] %s 查询失败' % (time.strftime('%H:%M:%S'), tid), flush=True)
                alive = True; continue
            st = task.get('status')
            if last.get(tid) != st:
                print('[%s] %s -> %s' % (time.strftime('%H:%M:%S'), tid, st), flush=True)
                last[tid] = st
            if st not in ('done', 'closed', 'failed', 'cancelled'):
                alive = True
            perm = task.get('pendingPermission')
            if perm and args.auto_approve and (tid, perm) not in seen:
                seen.add((tid, perm))
                ev = call(base, '/api/tasks/%s/events?types=permission_request' % tid, token)
                opt, txt = None, ''
                for event in ev.get('events') or []:
                    if str(event.get('requestId') or '') == str(perm):
                        txt = json.dumps(event, ensure_ascii=False)
                        for o in event.get('options') or []:
                            if o.get('kind') == 'allow_once':
                                opt = o.get('optionId')
                if deny.search(txt):
                    print('[%s] 护栏拒绝 %s req%s' % (time.strftime('%H:%M:%S'), tid, perm), flush=True)
                    continue
                if not opt:
                    print('[%s] 无 allow_once %s req%s, 需人工' % (time.strftime('%H:%M:%S'), tid, perm), flush=True)
                    continue
                call(base, '/api/tasks/%s/permission' % tid, token, {'requestId': perm, 'optionId': opt, 'deny': False})
                print('[%s] 已批准 %s req%s' % (time.strftime('%H:%M:%S'), tid, perm), flush=True)
        if not alive:
            break
        time.sleep(args.interval)
    print('task-watch ended', flush=True)

def _dispatch(args, base, token, prof):
    """全覆盖子命令分发; 返回 None 表示已处理。"""
    cmd = args.cmd
    simple = {'hosts': '/api/agent/hosts', 'lead': '/api/agent/lead',
              'registry': '/api/agent/registry', 'task-list': '/api/tasks',
              'wi-list': '/api/workitems'}
    if cmd in simple:
        result = call(base, simple[cmd], token)
        if cmd in ('task-list', 'wi-list') and not args.json:
            return _summary(cmd, result)
        return _out(result)
    if cmd == 'call':
        method = args.method.upper()
        if method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD'):
            sys.exit('不支持的方法 %s (GET/POST/PUT/PATCH/DELETE)' % method)
        body = json.loads(args.json_body) if args.json_body else (None if method in ('GET', 'HEAD', 'DELETE') else {})
        return _out(call(base, args.path, token, body, timeout=args.timeout, method=method))
    if cmd == 'task-status':
        return _out(call(base, '/api/tasks/%s' % args.task_id, token))
    if cmd == 'task-close':
        return _out(call(base, '/api/tasks/%s/close' % args.task_id, token, {}))
    if cmd == 'task-wait':
        q = urllib.parse.urlencode({'after': args.after, 'timeout': args.timeout})
        return _out(call(base, '/api/tasks/%s/wait?%s' % (args.task_id, q),
                         token, timeout=args.timeout + 60))
    if cmd == 'task-message':
        body = {'text': args.text, 'mode': args.mode}
        if args.wait:
            body['wait'] = args.wait
        return _out(call(base, '/api/tasks/%s/message' % args.task_id, token,
                         body, timeout=(args.wait or 0) + 120))
    if cmd == 'task-permission':
        option = args.option
        if args.allow_once:
            ev = call(base, '/api/tasks/%s/events?types=permission_request'
                      % args.task_id, token)
            for event in ev.get('events') or []:
                if str(event.get('requestId') or '') == str(args.request_id):
                    for opt in event.get('options') or []:
                        if opt.get('kind') == 'allow_once':
                            option = opt.get('optionId')
            if not option:
                sys.exit('no allow_once option, escalate')
        body = {'requestId': args.request_id, 'deny': bool(args.deny)}
        if option:
            body['optionId'] = option
        return _out(call(base, '/api/tasks/%s/permission' % args.task_id,
                         token, body))
    if cmd == 'inbox':
        q = {'after': args.after}
        if args.wait:
            q['wait'] = args.wait
        return _out(call(base, '/api/agent/leads/inbox?'
                         + urllib.parse.urlencode(q), token, timeout=(args.wait or 0) + 60))
    if cmd == 'inbox-ack':
        return _out(call(base, '/api/agent/leads/inbox/ack', token, {'seq': args.seq}))
    if cmd == 'wi-show':
        return _out(call(base, '/api/workitems/%s' % args.wid, token))
    if cmd == 'wi-cancel':
        return _out(call(base, '/api/workitems/%s/cancel' % args.wid, token, {}))
    if cmd == 'wi-new':
        if args.json_body:
            body = json.loads(args.json_body)
        else:
            if bool(args.spec) == bool(args.spec_file):
                sys.exit('wi-new 需要 --spec 或 --spec-file 其一')
            if args.impl_model == args.verify_model:
                sys.exit('实施与验收模型必须不同')
            body = {'projectId': args.project, 'implModel': args.impl_model,
                    'verifyModel': args.verify_model, 'implEffort': args.impl_effort or '',
                    'verifyEffort': args.verify_effort or '', 'footprint': args.footprint,
                    'forceParallel': args.force_parallel}
            if args.spec_file:
                body['specText'] = open(args.spec_file, encoding='utf-8').read()
            else:
                body['specPath'] = args.spec
            if args.title:
                body['title'] = args.title
        return _out(call(base, '/api/workitems', token, body, timeout=300))
    if cmd == 'wi-decide':
        body = {'action': args.action, 'text': args.text}
        if args.target:
            body['target'] = args.target
        return _out(call(base, '/api/workitems/%s/decision' % args.wid,
                         token, body))
    if cmd == 'feedback':
        if args.get:
            return _out(call(base, '/api/agent/feedback/%s' % args.get, token))
        if not args.text:
            sys.exit('feedback needs text or --get ID')
        body = {'idempotency_key': str(uuid.uuid4()), 'client': {'platform': 'web', 'app_version': 'agent'},
                'context': {'route': '/agent', 'page_id': 'AgentFeedback'},
                'message': args.text[:500]}
        return _out(call(base, '/api/feedback', token, body))
    if cmd == 'sftp-list':
        return _out(call(base, '/api/agent/sftp/list', token, {'node': args.node, 'path': args.path}))
    if cmd == 'sftp-get':
        r = call(base, '/api/agent/sftp/get', token, {'node': args.node, 'path': args.path,
                  'offset': args.offset, 'length': args.length}, timeout=300)
        data = base64.b64decode(r.get('contentB64') or '')
        if args.out:
            with open(args.out, 'wb') as f:
                f.write(data)
            return _out({'written': args.out, 'bytes': len(data), 'total': r.get('total')})
        return _out({'text': data.decode('utf-8', 'replace'), 'total': r.get('total')})
    if cmd == 'sftp-put':
        with open(args.local_file, 'rb') as f:
            data = f.read()
        return _out(call(base, '/api/agent/sftp/put', token, {'node': args.node, 'path': args.remote_path,
                          'contentB64': base64.b64encode(data).decode(),
                          'sha256': hashlib.sha256(data).hexdigest(), 'mkdirs': not args.no_mkdirs}, timeout=300))
    if cmd == 'federation':
        body = json.loads(args.json_body) if (args.json_body or '').startswith('{') else None
        if args.action in ('invite', 'update-all', 'update-status'):
            return _out(call(base, '/api/agent/federation/' + args.action, token,
                             None if args.action == 'update-status' else (body or {}),
                             timeout=300 if args.action == 'update-all' else 30))
        if args.action == 'join-out':
            return _out(call(base, '/api/agent/federation/join-out', token, body or
                             {'hub': args.hub, 'code': args.code, 'id': args.id, 'name': args.name}, timeout=120))
        if args.action == 'remove-member':
            vals = ([args.json_body] if body is None and args.json_body else []) + list(args.ids) + ([args.id] if args.id else [])
            ids = (body or {}).get('ids') or [x for v in vals for x in str(v).split(',') if x]
            if not ids: sys.exit('用法: federation remove-member <id> [<id>...]')
            return _out(call(base, '/api/agent/federation/remove-member', token, {'ids': ids}))
        if args.action == 'direct-ticket':
            body = body or {'member': args.member or args.id or args.json_body or ''}
            if args.tier: body['tier'] = args.tier
            if not body.get('member'): sys.exit('用法: federation direct-ticket <member> [--tier read|write|full-scope]')
            return _out(call(base, '/api/agent/federation/direct-ticket', token, body))
    return False

def main(argv=None):
    parser = argparse.ArgumentParser(prog='deskport')
    parser.add_argument('--profile', default='')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('login'); p.add_argument('url')
    p.add_argument('--name', default='cli-agent'); p.add_argument('--token', default=''); p.add_argument('--profile', default='')
    p = sub.add_parser('profile'); p.add_argument('action', choices=['list', 'use'])
    p.add_argument('name', nargs='?', default='')
    for name in ('status', 'hosts', 'lead', 'registry'):
        sub.add_parser(name)
    for name in ('nodes', 'task-list', 'wi-list'):
        p = sub.add_parser(name); p.add_argument('--json', action='store_true')
    p = sub.add_parser('exec'); p.add_argument('--node', default='')
    p.add_argument('--cwd', default=''); p.add_argument('--shell', default=''); p.add_argument('command', nargs=argparse.REMAINDER)
    p = sub.add_parser('task'); p.add_argument('--node', default='')
    p.add_argument('--cwd', default=''); p.add_argument('--title', default=''); p.add_argument('--mode', default=''); p.add_argument('--model', default='')
    p.add_argument('--effort', default=''); p.add_argument('prompt')
    p = sub.add_parser('call'); p.add_argument('method'); p.add_argument('path')
    p.add_argument('json_body', nargs='?'); p.add_argument('--timeout', type=int, default=120)
    for name in ('task-status', 'task-close'):
        p = sub.add_parser(name); p.add_argument('task_id')
    p = sub.add_parser('task-wait'); p.add_argument('task_id')
    p.add_argument('--after', type=int, default=0); p.add_argument('--timeout', type=int, default=300)
    p = sub.add_parser('task-message'); p.add_argument('task_id')
    p.add_argument('text'); p.add_argument('--mode', default='queue'); p.add_argument('--wait', type=int)
    p = sub.add_parser('task-permission'); p.add_argument('task_id')
    p.add_argument('request_id', nargs='?', default='')
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--option'); g.add_argument('--allow-once', action='store_true')
    g.add_argument('--deny', action='store_true')
    p = sub.add_parser('inbox'); p.add_argument('--after', type=int, default=0)
    p.add_argument('--wait', type=int)
    p = sub.add_parser('inbox-ack'); p.add_argument('seq', type=int)
    p = sub.add_parser('wi-show'); p.add_argument('wid')
    p = sub.add_parser('wi-cancel'); p.add_argument('wid')
    p = sub.add_parser('wi-new'); p.add_argument('json_body', nargs='?')
    p.add_argument('--project'); p.add_argument('--spec'); p.add_argument('--spec-file'); p.add_argument('--impl-model')
    p.add_argument('--verify-model'); p.add_argument('--impl-effort'); p.add_argument('--verify-effort'); p.add_argument('--title')
    p.add_argument('--footprint', nargs='+'); p.add_argument('--force-parallel', action='store_true')
    p = sub.add_parser('wi-decide'); p.add_argument('wid')
    p.add_argument('action', choices=['continue', 'rework', 'integrate', 'cancel']); p.add_argument('--text', default=''); p.add_argument('--target', default='')
    p = sub.add_parser('feedback'); p.add_argument('text', nargs='?')
    p.add_argument('--get', metavar='ID')
    p = sub.add_parser('sftp-list'); p.add_argument('--node', default='local')
    p.add_argument('path')
    p = sub.add_parser('sftp-get'); p.add_argument('--node', default='local')
    p.add_argument('path'); p.add_argument('--out'); p.add_argument('--offset', type=int, default=0)
    p.add_argument('--length', type=int, default=8 * 1024 * 1024)
    p = sub.add_parser('sftp-put'); p.add_argument('--node', default='local')
    p.add_argument('local_file'); p.add_argument('remote_path'); p.add_argument('--no-mkdirs', action='store_true')
    p = sub.add_parser('federation')
    p.add_argument('action', choices=['invite', 'join-out', 'update-all', 'update-status', 'remove-member', 'direct-ticket'])
    p.add_argument('json_body', nargs='?'); p.add_argument('ids', nargs='*')
    p.add_argument('--hub'); p.add_argument('--code'); p.add_argument('--id'); p.add_argument('--name')
    p.add_argument('--member'); p.add_argument('--tier')
    p = sub.add_parser('task-watch'); p.add_argument('task_ids', nargs='+')
    p.add_argument('--interval', type=int, default=20); p.add_argument('--auto-approve', action='store_true')
    p.add_argument('--deny', default=r'promote\.sh|git\s+push|13214|PROD|push|生产'); p.add_argument('--max-hours', type=float, default=6)
    args = parser.parse_args(argv)
    cfg = load_config()
    if args.cmd == 'login':
        return cmd_login(args)
    if args.cmd == 'profile':
        if args.action == 'use':
            if args.name not in cfg.get('profiles', {}):
                sys.exit('没有 profile %r' % args.name)
            cfg['default'] = args.name; save_config(cfg)
            print('默认 profile:', args.name)
        else:
            for name, prof in cfg.get('profiles', {}).items():
                print('%s %s %s lead=%s' % ('*' if name == cfg.get('default') else ' ',
                                            name, prof.get('url') or prof.get('base') or '', prof.get('lead')))
        return
    _name, prof = profile(cfg, args.profile)
    base, token = prof.get('url') or prof.get('base') or '', prof['token']
    if args.cmd == 'nodes':
        result = call(base, '/api/tasks/nodes', token)
        return _out(result) if args.json else _summary('nodes', result)
    if args.cmd == 'task-watch':
        return _task_watch(args, base, token)
    if args.cmd == 'status':
        print(json.dumps(call(base, '/api/agent/handbook?format=json', token),
                         ensure_ascii=False)[:400])
        return
    if args.cmd == 'exec':
        parts = args.command[1:] if args.command[:1] == ['--'] else args.command
        # 参数边界: POSIX 目标 shlex.join 保引号; Windows 目标 list2cmdline;
        # shell 未知时按 POSIX (pwsh/powershell 用 list2cmdline)
        if args.shell in ('pwsh', 'powershell', 'cmd'):
            command = subprocess.list2cmdline(parts)
        else:
            command = shlex.join(parts)
        if not command:
            sys.exit('缺少命令: deskport exec -- <command>')
        body = {'node': args.node or prof.get('node', 'local'), 'command': command, 'cwd': args.cwd or prof.get('cwd', '')}
        if args.shell:
            body['shell'] = args.shell
        result = call(base, '/api/agent/ssh/exec', token, body, timeout=660, timeout_exit=124)
        sys.stdout.write(result.get('out') or result.get('stdout') or ''); sys.stderr.write(result.get('err') or result.get('stderr') or '')
        if result.get('timedOut') or result.get('reason') == 'timeout':
            sys.exit(124)   # 与 GNU timeout 一致; 服务端超时 exit=None 不能当 0
        code = result.get('exit')
        sys.exit(code if code is not None else (result.get('exitCode') or 0))
    if args.cmd == 'task':
        body = {'prompt': args.prompt, 'title': args.title, 'node': args.node or prof.get('node', 'local'),
                'cwd': args.cwd or prof.get('cwd', '')}
        for key in ('mode', 'model', 'effort'):
            if getattr(args, key):
                body[key] = getattr(args, key)
        return _out(call(base, '/api/tasks', token, body, timeout=180))
    if _dispatch(args, base, token, prof) is False:
        sys.exit('未知命令 %s' % args.cmd)

if __name__ == '__main__':
    main()
