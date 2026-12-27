# -*- coding: utf-8 -*-
"""Deskport CLI 子命令分发 (从 deskport_cli 拆出守 400 行预算):
task-*/sftp-*/wi-*/federation/call/inbox/feedback 与 task-watch。
call_fn 由 deskport_cli.call 注入 (profile/token 已绑定在调用方)。"""
import base64, hashlib, json, mimetypes, os, re, sys, tempfile, time
import urllib.parse, urllib.request, uuid
import deskport_cli_envelope as envelope
CliExit = envelope.CliExit


def json_body(text, what='JSON 参数'):
    """解析用户给的 JSON, 报错说清位置与示例, 不抛 traceback。"""
    try:
        return json.loads(text)
    except (ValueError, TypeError) as e:
        sys.exit('错误: %s 不是合法 JSON (%s); 示例: \'{"key": "value"}\'' % (what, e))


_out = envelope.out   # --json 时包 versioned envelope，否则原样 JSON
def _summary(cmd, result):
    """nodes/task-list/wi-list 摘要表格; 结构不符回退 JSON。"""
    tables = {
        'nodes': ('nodes', '%-18s %-8s %-8s %s', ('节点', '在线', '系统', '默认目录'),
                  lambda n: (n.get('name'), n.get('online'), n.get('os') or '', n.get('defaultCwd') or '')),
        'task-list': ('tasks', '%-14s %-22s %-14s %s', ('任务', '状态', '节点', '标题'),
                      lambda t: (t.get('id'), '%s(%s)' % (t.get('status'), t.get('waitingReason')) if t.get('waitingReason') else t.get('status'), t.get('node') or '', t.get('title') or '')),
        'wi-list': ('workItems', '%-14s %-12s %s', ('工作项', '状态', '标题'),
                    lambda w: (w.get('id'), w.get('state') or w.get('status'), w.get('title') or ''))}
    try:
        key, fmt, head, row = tables[cmd]
        print(fmt % head)
        for item in result.get(key) or []:
            print(fmt % row(item))
        if cmd == 'task-list' and isinstance(result, dict):
            total = result.get('total')
            if total is not None:
                sc = result.get('statusCounts') or {}
                counts = ', '.join('%s=%d' % (k, v) for k, v in sorted(sc.items()))
                print('--- 共 %d 条（本页 %d 条，offset=%d）%s' % (total, len(result.get('tasks') or []), int(result.get('offset') or 0), (' [%s]' % counts) if counts else ''))
            if result.get('truncated'):
                print(result.get('truncationNotice') or '警告: 列表已截断，请使用 --limit/--offset 或 --status/--waiting-reason 过滤')
    except Exception:
        _out(result)
def _watch(args, event, **data):
    if envelope.json_mode():
        print(json.dumps(envelope.envelope_ok(dict(event=event, **data)),
                         ensure_ascii=False), flush=True)
    else:
        print('[%s] %s' % (time.strftime('%H:%M:%S'), data.pop('text', event)),
              flush=True)
def task_watch(args, base, token, call_fn):
    try:
        deny = re.compile(args.deny, re.I)
    except re.error as e:
        sys.exit('错误: --deny 不是合法正则 (%s): %r' % (e, args.deny))
    seen, last = set(), {}
    start = time.time()
    while time.time() - start < args.max_hours * 3600:
        alive = False
        for tid in args.task_ids:
            try:
                task = (call_fn(base, '/api/tasks/%s' % tid, token) or {}).get('task') or {}
            except SystemExit:
                _watch(args, 'query_failed', taskId=tid,
                       text='%s 查询失败' % tid)
                alive = True; continue
            st = task.get('status')
            if last.get(tid) != st:
                _watch(args, 'status', taskId=tid, status=st,
                       text='%s -> %s' % (tid, st))
                last[tid] = st
            if st not in ('done', 'closed', 'failed', 'cancelled'):
                alive = True
            perm = task.get('pendingPermission')
            if perm and args.auto_approve and (tid, perm) not in seen:
                seen.add((tid, perm))
                ev = call_fn(base, '/api/tasks/%s/events?types=permission_request' % tid, token)
                opt, txt = None, ''
                for event in ev.get('events') or []:
                    if str(event.get('requestId') or '') == str(perm):
                        txt = json.dumps(event, ensure_ascii=False)
                        for o in event.get('options') or []:
                            if o.get('kind') == 'allow_once':
                                opt = o.get('optionId')
                if deny.search(txt):
                    _watch(args, 'deny_guard', taskId=tid, requestId=perm,
                           text='护栏拒绝 %s req%s' % (tid, perm)); continue
                if not opt:
                    _watch(args, 'no_allow_once', taskId=tid, requestId=perm,
                           text='无 allow_once %s req%s, 需人工' % (tid, perm)); continue
                call_fn(base, '/api/tasks/%s/permission' % tid, token, {'requestId': perm, 'optionId': opt, 'deny': False})
                _watch(args, 'approved', taskId=tid, requestId=perm,
                       text='已批准 %s req%s' % (tid, perm))
        if not alive:
            break
        time.sleep(args.interval)
    _watch(args, 'ended', text='task-watch ended')
def dispatch(args, base, token, prof, call_fn):
    """全覆盖子命令分发; 返回 None 表示已处理。"""
    cmd = args.cmd
    if cmd == 'task-list':
        q = {}
        if getattr(args, 'limit', None) is not None: q['limit'] = args.limit
        if getattr(args, 'offset', None) is not None: q['offset'] = args.offset
        if getattr(args, 'status', ''): q['status'] = args.status
        if getattr(args, 'waiting_reason', ''): q['waitingReason'] = args.waiting_reason
        if getattr(args, 'node', ''): q['node'] = args.node
        if getattr(args, 'q', ''): q['q'] = args.q
        if getattr(args, 'include_archive', False): q['includeArchive'] = '1'
        if getattr(args, 'stale', False): q['stale'] = '1'
        if getattr(args, 'stale_days', None) is not None: q['staleDays'] = args.stale_days
        if getattr(args, 'resume_pending', False): q['resumePending'] = '1'
        path = '/api/tasks' + (('?' + urllib.parse.urlencode(q)) if q else '')
        result = call_fn(base, path, token)
        return _out(result) if args.json else _summary('task-list', result)
    if cmd == 'task-bulk-close':
        body = {'dryRun': not bool(getattr(args, 'apply', False)),
                'force': bool(getattr(args, 'force', False))}
        if getattr(args, 'ids', None): body['ids'] = args.ids
        if getattr(args, 'status', ''): body['status'] = args.status
        if getattr(args, 'waiting_reason', ''): body['waitingReason'] = args.waiting_reason
        if getattr(args, 'older_than_days', None) is not None: body['olderThanDays'] = args.older_than_days
        elif getattr(args, 'stale', False): body['olderThanDays'] = 7.0
        if getattr(args, 'node', ''): body['node'] = args.node
        return _out(call_fn(base, '/api/tasks/bulk-close', token, body))
    if cmd == 'task-resume-queue':
        if getattr(args, 'resume', ''):
            body = {'action': 'resume', 'mode': getattr(args, 'mode', 'default') or 'default'}
            if getattr(args, 'text', ''): body['text'] = args.text
            return _out(call_fn(base, '/api/tasks/%s/resume-pending/action' % args.resume, token, body))
        if getattr(args, 'close', ''):
            return _out(call_fn(base, '/api/tasks/%s/resume-pending/action' % args.close, token, {'action': 'close'}))
        q = {'includeStalePaused': '1'} if getattr(args, 'include_stale_paused', False) else {}
        path = '/api/tasks/resume-pending' + (('?' + urllib.parse.urlencode(q)) if q else '')
        res = call_fn(base, path, token)
        return _out(res) if getattr(args, 'json', False) else _summary('task-list', res)
    if cmd == 'policy-presets':
        return _out(call_fn(base, '/api/tasks/policy-presets', token))
    if cmd == 'ops-summary':
        path = '/api/agent/ops/summary' + ('?probe=1' if getattr(args, 'probe', False) else '')
        res = call_fn(base, path, token)
        if getattr(args, 'json', False): return _out(res)
        links = res.get('links') or {}
        tasks = res.get('tasks') or {}
        print('Deskport Ops Summary | build=%s | links=%s (reachable=%s)' % (res.get('build', ''), links.get('overallStatus', ''), links.get('deskportReachable')))
        print('  %s' % (links.get('message') or ''))
        print('  tasks: active=%s running=%s queued=%s waiting=%s paused=%s resumePending=%s stale=%s' % (tasks.get('activeTotal', 0), tasks.get('running', 0), tasks.get('queued', 0), tasks.get('waiting', 0), tasks.get('paused', 0), tasks.get('resumePendingCount', 0), tasks.get('staleCount', 0)))
        print('  nodes: %d | diskTotalBytes: %s' % (len(res.get('nodes') or []), (res.get('disk') or {}).get('totalBytes', 0)))
        return None
    if cmd == 'task-archive':
        if getattr(args, 'action', 'list') == 'run':
            body = {'dryRun': not bool(getattr(args, 'apply', False))}
            return _out(call_fn(base, '/api/tasks/archive/run', token, body))
        q = {}
        if getattr(args, 'limit', None) is not None: q['limit'] = args.limit
        if getattr(args, 'offset', None) is not None: q['offset'] = args.offset
        if getattr(args, 'status', ''): q['status'] = args.status
        if getattr(args, 'q', ''): q['q'] = args.q
        path = '/api/tasks/archive' + (('?' + urllib.parse.urlencode(q)) if q else '')
        res = call_fn(base, path, token)
        return _out(res) if args.json else _summary('task-list', res)
    if cmd == 'disk-usage':
        return _out(call_fn(base, '/api/tasks/disk-usage', token))
    if cmd == 'disk-hygiene':
        body = {'dryRun': not bool(getattr(args, 'apply', False))}
        return _out(call_fn(base, '/api/tasks/disk-hygiene', token, body))
    simple = {'hosts': '/api/agent/hosts', 'lead': '/api/agent/lead',
              'registry': '/api/agent/registry', 'wi-list': '/api/workitems'}
    if cmd in simple:
        result = call_fn(base, simple[cmd], token)
        if cmd in ('task-list', 'wi-list') and not args.json:
            return _summary(cmd, result)
        return _out(result)
    if cmd == 'call':
        method = args.method.upper()
        if method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD'):
            sys.exit('不支持的方法 %s (GET/POST/PUT/PATCH/DELETE)' % method)
        body = json_body(args.json_body, 'call 的 JSON body') if args.json_body else (None if method in ('GET', 'HEAD', 'DELETE') else {})
        return _out(call_fn(base, args.path, token, body, timeout=args.timeout, method=method))
    if cmd == 'task-status':
        return _out(call_fn(base, '/api/tasks/%s' % args.task_id, token))
    if cmd == 'task-close':
        return _out(call_fn(base, '/api/tasks/%s/close' % args.task_id, token, {}))
    if cmd == 'task-cancel':
        return _out(call_fn(base, '/api/tasks/%s/cancel' % args.task_id, token, {}))
    if cmd == 'task-answer':
        return _out(call_fn(base, '/api/tasks/%s/answer' % args.task_id, token, {'requestId': args.request_id, 'text': args.text}))
    if cmd == 'task-result':
        if args.json_file:
            raw = sys.stdin.read() if args.json_file == '-' else \
                open(args.json_file, encoding='utf-8').read()
            body = json_body(raw, 'task-result 的 JSON 文件')
        elif args.json_body:
            body = json_body(args.json_body, 'task-result 的 JSON')
        else:
            sys.exit('用法: task-result <task_id> <JSON> 或 --json-file <文件|->')
        return _out(call_fn(base, '/api/tasks/%s/result' % args.task_id, token, body))
    if cmd == 'task-wait':
        q = urllib.parse.urlencode({'after': args.after, 'timeout': args.timeout})
        return _out(call_fn(base, '/api/tasks/%s/wait?%s' % (args.task_id, q), token, timeout=args.timeout + 60))
    if cmd == 'task-message':
        body = {'text': args.text, 'mode': args.mode}
        if args.wait:
            body['wait'] = args.wait
        return _out(call_fn(base, '/api/tasks/%s/message' % args.task_id, token, body, timeout=(args.wait or 0) + 120))
    if cmd == 'task-permission':
        option = args.option
        if args.allow_once:
            ev = call_fn(base, '/api/tasks/%s/events?types=permission_request'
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
        return _out(call_fn(base, '/api/tasks/%s/permission' % args.task_id, token, body))
    if cmd == 'inbox':
        q = {'after': args.after}
        if args.wait:
            q['wait'] = args.wait
        return _out(call_fn(base, '/api/agent/leads/inbox?' + urllib.parse.urlencode(q), token, timeout=(args.wait or 0) + 60))
    if cmd == 'inbox-ack':
        return _out(call_fn(base, '/api/agent/leads/inbox/ack', token, {'seq': args.seq}))
    if cmd == 'peer-message':
        body = {'to': args.to, 'text': args.text}
        if args.ref:
            body['ref'] = args.ref
        if args.context:
            ctx = json_body(args.context, 'peer-message 的 --context')
            if not isinstance(ctx, dict):
                sys.exit('--context 必须是 JSON 对象')
            body['context'] = ctx
        if args.attach:
            # 预检（Neon P1-4）：数量/单文件/总量与服务端同口径，先于读文件
            if len(args.attach) > 5:
                sys.exit('错误: --attach 最多 5 个（当前 %d 个）' % len(args.attach))
            sizes = []
            for path in args.attach:
                if not os.path.isfile(path):
                    sys.exit('错误: 附件不存在或不是文件: %s' % path)
                sizes.append(os.path.getsize(path))
            if max(sizes) > 5 * 1024 * 1024 or sum(sizes) > 10 * 1024 * 1024:
                sys.exit('错误: 附件超限（单文件≤5MB、总大小≤10MB）')
            body['attachments'], expect = [], []
            for path in args.attach:
                with open(path, 'rb') as f:
                    data = f.read()
                expect.append({'name': os.path.basename(path),
                               'size': len(data),
                               'sha256': hashlib.sha256(data).hexdigest()})
                body['attachments'].append({
                    'name': os.path.basename(path),
                    'contentType': mimetypes.guess_type(path)[0] or 'application/octet-stream',
                    'dataBase64': base64.b64encode(data).decode()})
        result = call_fn(base, '/api/agent/message', token, body)
        if args.attach:
            got = (result or {}).get('attachments') or []
            bad = [e['name'] for e, g in zip(expect, got)
                   if g.get('sha256') != e['sha256']
                   or g.get('size') != e['size']]
            if len(got) != len(args.attach) or bad:
                # 旧服务端静默丢附件仍返 202 / sha256+size 对不上：明确报警
                # （消息已落箱、附件未确认送达；data 带已完成部分）
                raise CliExit('错误: 服务端未确认附件完整性（疑似旧版本丢弃'
                              '附件或 sha256/size 不符: %s）；消息 seq=%s '
                              '已落箱但附件未确认送达'
                              % (', '.join(bad) or '数量不符',
                                 (result or {}).get('seq')),
                              code='attachment_unconfirmed', data=result)
        return _out(result)
    if cmd == 'inbox-attachment':
        req = urllib.request.Request(
            base.rstrip('/') + '/api/agent/leads/inbox/%d/attachments/%d' % (args.seq, args.idx),
            headers={'X-Agent-Token': token})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
        except Exception as e:
            sys.exit('错误: 附件下载失败 %s' % e)
        digest = hashlib.sha256(data).hexdigest()
        expect = str(getattr(args, 'expect_sha256', '') or '').lower()
        if expect and expect != digest:
            raise CliExit('错误: 附件 sha256 不符（期望 %s，实际 %s），'
                          '未落盘' % (expect, digest),
                          code='attachment_sha256_mismatch',
                          data={'size': len(data), 'sha256': digest})
        # 原子写（Neon P1-4）：同目录临时文件 + replace，失败不留半截
        outDir = os.path.dirname(os.path.abspath(args.out))
        fd, tmp = tempfile.mkstemp(dir=outDir, prefix='.tmp-attach-')
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
            os.replace(tmp, args.out)
        except BaseException:
            if os.path.exists(tmp): os.unlink(tmp)
            raise
        return _out({'ok': True, 'out': args.out, 'size': len(data),
                     'sha256': digest})
    if cmd == 'webhook':
        if args.action == 'get':
            return _out(call_fn(base, '/api/agent/leads/webhook', token))
        if args.action == 'delete':
            return _out(call_fn(base, '/api/agent/leads/webhook', token,
                                method='DELETE'))
        if args.action == 'test':
            return _out(call_fn(base, '/api/agent/leads/webhook/test', token, {}))
        if not args.url:
            sys.exit('webhook set 需要 url')
        body = {'url': args.url, 'includeText': args.include_text}
        if args.secret:
            body['secret'] = args.secret
        if args.kinds:
            body['kinds'] = [k.strip() for k in args.kinds.split(',') if k.strip()]
        return _out(call_fn(base, '/api/agent/leads/webhook', token, body))
    if cmd == 'wi-show':
        return _out(call_fn(base, '/api/workitems/%s' % args.wid, token))
    if cmd == 'wi-cancel':
        return _out(call_fn(base, '/api/workitems/%s/cancel' % args.wid, token, {}))
    if cmd == 'wi-new':
        if args.json_body:
            body = json_body(args.json_body, 'wi-new 的 JSON')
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
        return _out(call_fn(base, '/api/workitems', token, body, timeout=300))
    if cmd == 'wi-decide':
        body = {'action': args.action, 'text': args.text}
        if args.target:
            body['target'] = args.target
        return _out(call_fn(base, '/api/workitems/%s/decision' % args.wid, token, body))
    if cmd == 'feedback':
        if args.get:
            return _out(call_fn(base, '/api/agent/feedback/%s' % args.get, token))
        if not args.text:
            sys.exit('feedback needs text or --get ID')
        body = {'idempotency_key': str(uuid.uuid4()), 'client': {'platform': 'web', 'app_version': 'agent'},
                'context': {'route': '/agent', 'page_id': 'AgentFeedback'},
                'message': args.text[:500]}
        return _out(call_fn(base, '/api/feedback', token, body))
    if cmd == 'sftp-list':
        return _out(call_fn(base, '/api/agent/sftp/list', token, {'node': args.node, 'path': args.path}))
    if cmd == 'sftp-get':
        r = call_fn(base, '/api/agent/sftp/get', token, {'node': args.node, 'path': args.path,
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
        return _out(call_fn(base, '/api/agent/sftp/put', token, {'node': args.node, 'path': args.remote_path,
                          'contentB64': base64.b64encode(data).decode(),
                          'sha256': hashlib.sha256(data).hexdigest(), 'mkdirs': not args.no_mkdirs}, timeout=300))
    if cmd in ('sftp-delete', 'sftp-mkdir'):
        op = cmd.split('-', 1)[1]
        body = {'node': args.node, 'path': args.path}
        if op == 'delete' and args.recursive:
            body['recursive'] = True
        return _out(call_fn(base, '/api/agent/sftp/' + op, token, body))
    if cmd == 'sftp-rename':
        return _out(call_fn(base, '/api/agent/sftp/rename', token, {'node': args.node, 'from': args.src, 'to': args.dst}))
    if cmd == 'federation':
        body = json_body(args.json_body, 'federation 的 JSON') if (args.json_body or '').startswith('{') else None
        if args.action in ('invite', 'update-all', 'update-status'):
            return _out(call_fn(base, '/api/agent/federation/' + args.action, token, None if args.action == 'update-status' else (body or {}), timeout=300 if args.action == 'update-all' else 30))
        if args.action == 'join-out':
            return _out(call_fn(base, '/api/agent/federation/join-out', token, body or {'hub': args.hub, 'code': args.code, 'id': args.id, 'name': args.name}, timeout=120))
        if args.action == 'remove-member':
            vals = ([args.json_body] if body is None and args.json_body else []) + list(args.ids) + ([args.id] if args.id else [])
            ids = (body or {}).get('ids') or [x for v in vals for x in str(v).split(',') if x]
            if not ids: sys.exit('用法: federation remove-member <id> [<id>...]')
            return _out(call_fn(base, '/api/agent/federation/remove-member', token, {'ids': ids}))
        if args.action == 'direct-ticket':
            body = body or {'member': args.member or args.id or args.json_body or ''}
            if args.tier: body['tier'] = args.tier
            if not body.get('member'): sys.exit('用法: federation direct-ticket <member> [--tier read|write|full-scope]')
            return _out(call_fn(base, '/api/agent/federation/direct-ticket', token, body))
    return False
