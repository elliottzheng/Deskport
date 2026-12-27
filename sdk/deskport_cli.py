#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deskport CLI (正本): deskport login <url> 多实例 profile
(~/.deskport/config.json 600, 按实例 ID 认领, token 隔离)。
exec 参数边界: pwsh/powershell/cmd 用 list2cmdline, 其余 shlex.join;
shell 未知按 POSIX, Windows 目标请带 --shell。子命令分发在
deskport_cli_commands; .agents/skills/deskport/deskport.py 是单文件
技能客户端 (冻结, 新 CLI 功能只加这里)。"""
import argparse
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deskport_cli_commands as _commands  # noqa: E402
_out, _summary = _commands._out, _commands._summary

# task-watch 自动审批护栏缺省: 只留通用危险动作, 站点私有规则
# (端口/脚本名/环境名) 经 --deny 或 DESKPORT_TASK_WATCH_DENY 配置。
DEFAULT_DENY = r'git\s+push|--force|\bdeploy\b|production|生产环境'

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
            raw = resp.read().decode('utf-8', 'replace')
            try:
                return json.loads(raw)
            except ValueError:
                sys.exit('错误: 服务端返回非 JSON (%s...), 地址/profile 可能不对'
                         % raw[:80])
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
            poll = call(base, '/api/agent/cli/login/poll', body={'code': start['code'], 'pollSecret': start.get('pollSecret') or ''})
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

def main(argv=None):
    parser = argparse.ArgumentParser(prog='deskport')
    parser.add_argument('--profile', default='')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('login'); p.add_argument('url')
    p.add_argument('--name', default='cli-agent'); p.add_argument('--token', default=''); p.add_argument('--profile', default='')
    p = sub.add_parser('login-approve'); p.add_argument('code'); p.add_argument('short_code'); p.add_argument('--rebind', action='store_true', help='重绑同名已有主管(重置其token)')
    p = sub.add_parser('profile'); p.add_argument('action', choices=['list', 'use'])
    p.add_argument('name', nargs='?', default='')
    for name in ('status', 'hosts', 'lead', 'registry'):
        sub.add_parser(name)
    for name in ('nodes', 'wi-list', 'disk-usage'):
        p = sub.add_parser(name); p.add_argument('--json', action='store_true')
    p = sub.add_parser('task-list'); p.add_argument('--json', action='store_true')
    p.add_argument('--limit', type=int); p.add_argument('--offset', type=int)
    p.add_argument('--status', default=''); p.add_argument('--waiting-reason', default='')
    p.add_argument('--node', default=''); p.add_argument('--q', default='')
    p.add_argument('--include-archive', action='store_true')
    p.add_argument('--stale', action='store_true'); p.add_argument('--stale-days', type=float)
    p.add_argument('--resume-pending', action='store_true')
    p = sub.add_parser('task-bulk-close'); p.add_argument('--ids', nargs='*')
    p.add_argument('--status', default=''); p.add_argument('--waiting-reason', default='')
    p.add_argument('--older-than-days', type=float); p.add_argument('--stale', action='store_true')
    p.add_argument('--node', default=''); p.add_argument('--apply', action='store_true')
    p.add_argument('--force', action='store_true')
    p = sub.add_parser('task-resume-queue'); p.add_argument('--json', action='store_true')
    p.add_argument('--include-stale-paused', action='store_true')
    p.add_argument('--resume', default=''); p.add_argument('--close', default='')
    p.add_argument('--mode', default='default'); p.add_argument('--text', default='')
    p = sub.add_parser('policy-presets'); p.add_argument('--json', action='store_true')
    p = sub.add_parser('ops-summary'); p.add_argument('--probe', action='store_true')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('task-archive'); p.add_argument('action', choices=['list', 'run'], default='list', nargs='?')
    p.add_argument('--limit', type=int); p.add_argument('--offset', type=int)
    p.add_argument('--status', default=''); p.add_argument('--q', default='')
    p.add_argument('--apply', action='store_true'); p.add_argument('--json', action='store_true')
    p = sub.add_parser('disk-hygiene'); p.add_argument('--apply', action='store_true')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('exec'); p.add_argument('--node', default='')
    p.add_argument('--cwd', default=''); p.add_argument('--shell', default='')
    p.add_argument('--timeout', type=int, default=600, metavar='秒',
                   help='命令超时秒数 (服务端上限 600, 缺省 600)')
    p.add_argument('command', nargs=argparse.REMAINDER)
    p = sub.add_parser('task'); p.add_argument('--node', default='')
    p.add_argument('--cwd', default=''); p.add_argument('--title', default=''); p.add_argument('--mode', default=''); p.add_argument('--model', default='')
    p.add_argument('--effort', default=''); p.add_argument('--policy-preset', default=''); p.add_argument('--project', default=''); p.add_argument('prompt')
    p = sub.add_parser('call'); p.add_argument('method'); p.add_argument('path')
    p.add_argument('json_body', nargs='?'); p.add_argument('--timeout', type=int, default=120)
    for name in ('task-status', 'task-close', 'task-cancel'):
        p = sub.add_parser(name); p.add_argument('task_id')
    p = sub.add_parser('task-wait'); p.add_argument('task_id')
    p.add_argument('--after', type=int, default=0); p.add_argument('--timeout', type=int, default=300)
    p = sub.add_parser('task-message'); p.add_argument('task_id')
    p.add_argument('text'); p.add_argument('--mode', default='queue'); p.add_argument('--wait', type=int)
    p = sub.add_parser('task-answer'); p.add_argument('task_id')
    p.add_argument('request_id'); p.add_argument('text')
    p = sub.add_parser('task-result'); p.add_argument('task_id')
    p.add_argument('json_body', nargs='?', help='结果 JSON (或 --json-file)')
    p.add_argument('--json-file', help='结果 JSON 文件 (- 读 stdin)')
    p = sub.add_parser('task-permission'); p.add_argument('task_id')
    p.add_argument('request_id', nargs='?', default='')
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--option'); g.add_argument('--allow-once', action='store_true')
    g.add_argument('--deny', action='store_true')
    p = sub.add_parser('inbox'); p.add_argument('--after', type=int, default=0)
    p.add_argument('--wait', type=int)
    p = sub.add_parser('inbox-ack'); p.add_argument('seq', type=int)
    p = sub.add_parser('peer-message', help='平级消息给另一主管 (落对方收件箱)')
    p.add_argument('to', help='收方主管名或 lead id (registry 查)')
    p.add_argument('text'); p.add_argument('--ref', default='')
    p.add_argument('--context', help='上下文 JSON 对象')
    p.add_argument('--attach', action='append', default=[], help='附件文件路径，可重复（最多5个）')
    p = sub.add_parser('inbox-attachment', help='下载收件箱附件')
    p.add_argument('seq', type=int); p.add_argument('idx', type=int); p.add_argument('--out', required=True)
    p = sub.add_parser('webhook', help='外部主管 webhook 回调 set/get/delete/test')
    p.add_argument('action', choices=['set', 'get', 'delete', 'test'])
    p.add_argument('url', nargs='?'); p.add_argument('--secret', default='')
    p.add_argument('--kinds', help='逗号分隔 kind 过滤')
    p.add_argument('--include-text', action='store_true')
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
    for name in ('sftp-delete', 'sftp-mkdir'):
        p = sub.add_parser(name); p.add_argument('--node', default='local')
        p.add_argument('path')
        if name == 'sftp-delete':
            p.add_argument('--recursive', action='store_true')
    p = sub.add_parser('sftp-rename'); p.add_argument('--node', default='local')
    p.add_argument('src'); p.add_argument('dst')
    p = sub.add_parser('federation')
    p.add_argument('action', choices=['invite', 'join-out', 'update-all', 'update-status', 'remove-member', 'direct-ticket'])
    p.add_argument('json_body', nargs='?'); p.add_argument('ids', nargs='*')
    p.add_argument('--hub'); p.add_argument('--code'); p.add_argument('--id'); p.add_argument('--name')
    p.add_argument('--member'); p.add_argument('--tier')
    p = sub.add_parser('task-watch'); p.add_argument('task_ids', nargs='+')
    p.add_argument('--interval', type=int, default=20); p.add_argument('--auto-approve', action='store_true')
    p.add_argument('--deny', default=os.environ.get('DESKPORT_TASK_WATCH_DENY') or DEFAULT_DENY,
                   help='自动审批护栏正则 (命中拒绝); 站点规则在此或环境变量配置')
    p.add_argument('--max-hours', type=float, default=6)
    args = parser.parse_args(argv)
    cfg = load_config()
    if args.cmd == 'login':
        return cmd_login(args)
    if args.cmd == 'login-approve':
        _n, prof = profile(cfg, args.profile)
        r = call(prof.get('url') or prof.get('base') or '',
                 '/api/agent/cli/login/confirm', token=prof['token'],
                 body={'code': args.code, 'shortCode': args.short_code, 'rebind': args.rebind})
        print('已审批 CLI 登录申请 name=%s lead=%s rebind=%s revokedTokenIds=%s'
              % (r.get('name'), r.get('lead'), r.get('rebind'),
                 ','.join(r.get('revokedTokenIds') or [])))
        return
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
        return _commands.task_watch(args, base, token, call)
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
        if args.timeout <= 0:
            sys.exit('错误: exec --timeout 须为正整数秒')
        body = {'node': args.node or prof.get('node', 'local'), 'command': command,
                'cwd': args.cwd or prof.get('cwd', ''), 'timeoutSec': args.timeout}
        if args.shell:
            body['shell'] = args.shell
        result = call(base, '/api/agent/ssh/exec', token, body,
                      timeout=args.timeout + 60, timeout_exit=124)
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
        if getattr(args, 'policy_preset', ''): body['policyPreset'] = args.policy_preset
        if getattr(args, 'project', ''): body['projectId'] = args.project
        return _out(call(base, '/api/tasks', token, body, timeout=180))
    if _commands.dispatch(args, base, token, prof, call) is False:
        sys.exit('未知命令 %s' % args.cmd)

if __name__ == '__main__':
    main()
