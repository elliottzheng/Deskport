#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deskport CLI (智能体主管用): deskport login <url> 多实例 profile。

  deskport login http://10.126.126.2:6789 [--name muse] [--token dk_...]
  deskport profile list|use <name>
  deskport [--profile xmu] nodes|status
  deskport [--profile xmu] exec [--node local] [--cwd DIR] -- <command>
  deskport [--profile xmu] task [--node N] [--cwd DIR] [--title T] <prompt>

配置 ~/.deskport/config.json (600): profiles 按实例 ID 认领, 同实例换
地址重新 login 只更新 URL。token 按实例隔离, 永不串用。
"""
import argparse
import json
import os
import sys
import time
import base64
import hashlib
import urllib.parse
import urllib.request
import uuid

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


def call(base, path, token='', body=None, timeout=30):
    req = urllib.request.Request(
        base.rstrip('/') + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Content-Type': 'application/json',
                 **({'X-Agent-Token': token} if token else {})},
        method='POST' if body is not None else 'GET')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def profile(cfg, name=''):
    name = name or os.environ.get('DESKPORT_PROFILE') or cfg.get('default')
    prof = (cfg.get('profiles') or {}).get(name or '')
    if not prof:
        sys.exit('没有 profile %r, 先 deskport login <url>' % name)
    return name, prof


def cmd_login(args):
    base = args.url.rstrip('/')
    if args.token:
        result = {'token': args.token, 'name': args.name,
                  'instanceId': '', 'instanceName': ''}
    else:
        start = call(base, '/api/agent/cli/login/start',
                     body={'name': args.name})
        print('请打开链接确认登录 (短码 %s):\n%s%s'
              % (start['shortCode'], base, start['loginPath']))
        deadline = time.time() + start['expiresInSec']
        result = None
        while time.time() < deadline:
            time.sleep(2)
            poll = call(base, '/api/agent/cli/login/poll',
                        body={'code': start['code']})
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
    profiles[name] = {'url': base, 'token': result['token'],
                      'lead': result.get('lead') or '',
                      'instanceId': result.get('instanceId') or '',
                      'instanceName': result.get('instanceName') or '',
                      'node': profiles.get(name, {}).get('node', 'local'),
                      'cwd': profiles.get(name, {}).get('cwd', '')}
    cfg['default'] = cfg.get('default') or name
    save_config(cfg)
    print('已登录 %s -> profile %s (默认 %s)' % (base, name, cfg['default']))



def _out(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))


def _dispatch(args, base, token, prof):
    """全覆盖子命令分发; 返回 None 表示已处理。"""
    cmd = args.cmd
    simple = {
        'hosts': ('GET', '/api/agent/hosts', None),
        'lead': ('GET', '/api/agent/lead', None),
        'registry': ('GET', '/api/agent/registry', None),
        'task-list': ('GET', '/api/tasks', None),
        'wi-list': ('GET', '/api/workitems', None),
    }
    if cmd in simple:
        m, path, body = simple[cmd]
        return _out(call(base, path, token, body))
    if cmd == 'call':
        body = json.loads(args.json_body) if args.json_body else None
        if args.method.upper() == 'GET':
            body = None
        return _out(call(base, args.path, token, body, timeout=args.timeout))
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
                         + urllib.parse.urlencode(q), token,
                         timeout=(args.wait or 0) + 60))
    if cmd == 'inbox-ack':
        return _out(call(base, '/api/agent/leads/inbox/ack', token,
                         {'seq': args.seq}))
    if cmd == 'wi-show':
        return _out(call(base, '/api/workitems/%s' % args.wid, token))
    if cmd == 'wi-cancel':
        return _out(call(base, '/api/workitems/%s/cancel' % args.wid, token, {}))
    if cmd == 'wi-new':
        return _out(call(base, '/api/workitems', token,
                         json.loads(args.json_body), timeout=300))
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
        body = {'idempotency_key': str(uuid.uuid4()),
                'client': {'platform': 'web', 'app_version': 'agent'},
                'context': {'route': '/agent', 'page_id': 'AgentFeedback'},
                'message': args.text[:500]}
        return _out(call(base, '/api/feedback', token, body))
    if cmd == 'sftp-list':
        return _out(call(base, '/api/agent/sftp/list', token,
                         {'node': args.node, 'path': args.path}))
    if cmd == 'sftp-get':
        r = call(base, '/api/agent/sftp/get', token,
                 {'node': args.node, 'path': args.path,
                  'offset': args.offset, 'length': args.length}, timeout=300)
        data = base64.b64decode(r.get('contentB64') or '')
        if args.out:
            with open(args.out, 'wb') as f:
                f.write(data)
            return _out({'written': args.out, 'bytes': len(data),
                         'total': r.get('total')})
        return _out({'text': data.decode('utf-8', 'replace'),
                     'total': r.get('total')})
    if cmd == 'sftp-put':
        with open(args.local_file, 'rb') as f:
            data = f.read()
        return _out(call(base, '/api/agent/sftp/put', token,
                         {'node': args.node, 'path': args.remote_path,
                          'contentB64': base64.b64encode(data).decode(),
                          'sha256': hashlib.sha256(data).hexdigest(),
                          'mkdirs': not args.no_mkdirs}, timeout=300))
    if cmd == 'federation':
        if args.action == 'invite':
            return _out(call(base, '/api/agent/federation/invite', token, {}))
        if args.action == 'update-all':
            return _out(call(base, '/api/agent/federation/update-all',
                             token, {}, timeout=300))
        if args.action == 'join-out':
            return _out(call(base, '/api/agent/federation/join-out', token,
                             json.loads(args.json_body or '{}'), timeout=120))
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(prog='deskport')
    parser.add_argument('--profile', default='')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('login'); p.add_argument('url')
    p.add_argument('--name', default='cli-agent'); p.add_argument('--token', default='')
    p.add_argument('--profile', default='')
    p = sub.add_parser('profile'); p.add_argument('action', choices=['list', 'use'])
    p.add_argument('name', nargs='?', default='')
    for name in ('nodes', 'status', 'hosts', 'lead', 'registry',
                 'task-list', 'wi-list'):
        sub.add_parser(name)
    p = sub.add_parser('exec'); p.add_argument('--node', default='')
    p.add_argument('--cwd', default=''); p.add_argument('--shell', default='')
    p.add_argument('command', nargs=argparse.REMAINDER)
    p = sub.add_parser('task'); p.add_argument('--node', default='')
    p.add_argument('--cwd', default=''); p.add_argument('--title', default='')
    p.add_argument('--mode', default=''); p.add_argument('--model', default='')
    p.add_argument('--effort', default='')
    p.add_argument('prompt')
    p = sub.add_parser('call'); p.add_argument('method'); p.add_argument('path')
    p.add_argument('json_body', nargs='?')
    p.add_argument('--timeout', type=int, default=120)
    for name in ('task-status', 'task-close'):
        p = sub.add_parser(name); p.add_argument('task_id')
    p = sub.add_parser('task-wait'); p.add_argument('task_id')
    p.add_argument('--after', type=int, default=0)
    p.add_argument('--timeout', type=int, default=300)
    p = sub.add_parser('task-message'); p.add_argument('task_id')
    p.add_argument('text'); p.add_argument('--mode', default='queue')
    p.add_argument('--wait', type=int)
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
    p = sub.add_parser('wi-new'); p.add_argument('json_body')
    p = sub.add_parser('wi-decide'); p.add_argument('wid')
    p.add_argument('action', choices=['continue', 'rework', 'integrate', 'cancel'])
    p.add_argument('--text', default=''); p.add_argument('--target', default='')
    p = sub.add_parser('feedback'); p.add_argument('text', nargs='?')
    p.add_argument('--get', metavar='ID')
    p = sub.add_parser('sftp-list'); p.add_argument('--node', default='local')
    p.add_argument('path')
    p = sub.add_parser('sftp-get'); p.add_argument('--node', default='local')
    p.add_argument('path'); p.add_argument('--out')
    p.add_argument('--offset', type=int, default=0)
    p.add_argument('--length', type=int, default=8 * 1024 * 1024)
    p = sub.add_parser('sftp-put'); p.add_argument('--node', default='local')
    p.add_argument('local_file'); p.add_argument('remote_path')
    p.add_argument('--no-mkdirs', action='store_true')
    p = sub.add_parser('federation')
    p.add_argument('action', choices=['invite', 'join-out', 'update-all'])
    p.add_argument('json_body', nargs='?')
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
        return _out(call(base, '/api/tasks/nodes', token))
    if args.cmd == 'status':
        print(json.dumps(call(base, '/api/agent/handbook?format=json', token),
                         ensure_ascii=False)[:400])
        return
    if args.cmd == 'exec':
        command = ' '.join(args.command).lstrip('- ').strip()
        if not command:
            sys.exit('缺少命令: deskport exec -- <command>')
        body = {'node': args.node or prof.get('node', 'local'),
                'command': command, 'cwd': args.cwd or prof.get('cwd', '')}
        if args.shell:
            body['shell'] = args.shell
        result = call(base, '/api/agent/ssh/exec', token, body, timeout=660)
        sys.stdout.write(result.get('out') or result.get('stdout') or '')
        sys.stderr.write(result.get('err') or result.get('stderr') or '')
        sys.exit(result.get('exit', result.get('exitCode')) or 0)
    if args.cmd == 'task':
        body = {'prompt': args.prompt, 'title': args.title,
                'node': args.node or prof.get('node', 'local'),
                'cwd': args.cwd or prof.get('cwd', '')}
        for key in ('mode', 'model', 'effort'):
            if getattr(args, key):
                body[key] = getattr(args, key)
        return _out(call(base, '/api/tasks', token, body, timeout=180))
    if _dispatch(args, base, token, prof) is False:
        sys.exit('未知命令 %s' % args.cmd)


if __name__ == '__main__':
    main()
