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
import urllib.request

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


def main(argv=None):
    parser = argparse.ArgumentParser(prog='deskport')
    parser.add_argument('--profile', default='')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('login'); p.add_argument('url')
    p.add_argument('--name', default='cli-agent'); p.add_argument('--token', default='')
    p.add_argument('--profile', default='')
    p = sub.add_parser('profile'); p.add_argument('action', choices=['list', 'use'])
    p.add_argument('name', nargs='?', default='')
    sub.add_parser('nodes'); sub.add_parser('status')
    p = sub.add_parser('exec'); p.add_argument('--node', default='')
    p.add_argument('--cwd', default=''); p.add_argument('command', nargs=argparse.REMAINDER)
    p = sub.add_parser('task'); p.add_argument('--node', default='')
    p.add_argument('--cwd', default=''); p.add_argument('--title', default='')
    p.add_argument('prompt')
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
        print(json.dumps(call(base, '/api/tasks/nodes', token),
                         ensure_ascii=False, indent=2))
    elif args.cmd == 'status':
        print(json.dumps(call(base, '/api/agent/handbook?format=json', token),
                         ensure_ascii=False)[:400])
    elif args.cmd == 'exec':
        command = ' '.join(args.command).lstrip('- ').strip()
        if not command:
            sys.exit('缺少命令: deskport exec -- <command>')
        result = call(base, '/api/agent/ssh/exec', token,
                      {'node': args.node or prof.get('node', 'local'),
                       'command': command,
                       'cwd': args.cwd or prof.get('cwd', '')}, timeout=660)
        sys.stdout.write(result.get('out') or '')
        sys.stderr.write(result.get('err') or '')
        sys.exit(result.get('exit') or 0)
    elif args.cmd == 'task':
        result = call(base, '/api/tasks', token,
                      {'prompt': args.prompt, 'title': args.title,
                       'node': args.node or prof.get('node', 'local'),
                       'cwd': args.cwd or prof.get('cwd', '')})
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
