# -*- coding: utf-8 -*-
"""Codex 会话托管：与 AcpSession 同契约的第二个引擎后端。

经官方 app-server 协议（`codex app-server --listen stdio://`，JSON-RPC）
托管一个 Codex thread；事件映射成 ACP 形状的 update 进 ring，权限请求
映射成 permission_request 挂起等 Deskport 决策。纯标准库。

Neon 审阅口径（2027-01-02）：experimentalApi=false、codex 版本锁定
（PINNED_CODEX_VERSION，不符 fail-closed）、审批 fail-closed、并发由
worker 进程边界保证（一会话一进程）、与 kimi 引擎物理隔离（独立进程/
CODEX_HOME 可经环境变量 CODEX_WORKER_HOME 指定）。
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time

try:
    from acp_session import Ring, nowMs, CREATE_NO_WINDOW
except ModuleNotFoundError:
    from agent_node.acp_session import Ring, nowMs, CREATE_NO_WINDOW

PINNED_CODEX_VERSION = '0.180.0'
APPROVAL_METHODS = {
    'item/commandExecution/requestApproval',
    'item/fileChange/requestApproval',
    'item/permissions/requestApproval',
    'execCommandApproval',
    'applyPatchApproval',
}


def resolveCodexBin(codex_bin):
    """Windows 上裸名 codex 是 npm .cmd shim，CreateProcess 找不到。"""
    if codex_bin and os.path.sep in codex_bin:
        return codex_bin
    found = shutil.which(codex_bin or 'codex')
    return found or codex_bin or 'codex'


class CodexSession:
    """托管一个 codex app-server 子进程；接口与 AcpSession 对齐。"""

    engine = 'codex'

    def __init__(self, sid, cwd, mode, codex_bin, title='', model='', effort=''):
        self.sid = sid
        self.cwd = cwd
        self.mode = mode
        self.codex_bin = resolveCodexBin(codex_bin)
        self.title = (title or '')[:60]
        self.model = str(model or '').strip()
        self.effort = str(effort or '').strip()
        self.kimi_session_id = None      # 兼容字段：Codex thread id
        self.thread_id = None
        self.turn_id = None
        self.replayCount = 0
        self.replayPerms = 0
        self.created_at = nowMs()
        self.last_active = nowMs()
        self.running = False
        self.dead = False
        self.exit_code = None
        self.ring = Ring()
        self.proc = None
        self.stderr_lines = []
        self.agent_info = {}
        self.usage = None
        self._id = 0
        self._pending = {}
        self._lock = threading.Lock()
        self._decisions = {}
        self._turnQueue = []
        self._turnDone = None            # (event, resultBox) 当前 turn

    # ---- sandbox/approval 映射 ----
    def _policy(self):
        if self.mode == 'auto':
            return 'danger-full-access', 'never'
        return 'workspace-write', 'on-request'

    # ---- JSON-RPC transport ----
    def _send(self, obj):
        with self._lock:
            if not self.proc or not self.proc.stdin:
                raise RuntimeError('codex app-server 进程未启动')
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + '\n')
            self.proc.stdin.flush()

    def _request(self, method, params, timeout=60):
        import concurrent.futures
        last_err = None
        for attempt in range(5):
            fut = concurrent.futures.Future()
            with self._lock:
                self._id += 1
                req_id = self._id
                self._pending[req_id] = fut
            self._send({'jsonrpc': '2.0', 'id': req_id,
                        'method': method, 'params': params})
            try:
                return fut.result(timeout=timeout or None)
            except concurrent.futures.TimeoutError:
                raise RuntimeError('codex 请求超时: %s' % method)
            except RuntimeError as e:
                last_err = e
                if '-32001' not in str(e) and 'busy' not in str(e).lower():
                    raise
                time.sleep(min(2 ** attempt, 8))   # -32001 退避
            finally:
                with self._lock:
                    self._pending.pop(req_id, None)
        raise last_err

    def _readLoop(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                self._dispatch(obj)
        except Exception:
            pass
        finally:
            self._onExit()

    def _dispatch(self, obj):
        if obj.get('id') is not None and 'method' not in obj:
            with self._lock:
                fut = self._pending.get(obj.get('id'))
            if fut and not fut.done():
                if obj.get('error'):
                    err = obj['error']
                    fut.set_exception(RuntimeError(
                        '%s %s' % (err.get('code'), err.get('message') or err)))
                else:
                    fut.set_result(obj.get('result') or {})
            return
        method = obj.get('method') or ''
        params = obj.get('params') or {}
        if method in APPROVAL_METHODS:
            threading.Thread(target=self._handlePermission,
                             args=(params, obj.get('id'), method),
                             daemon=True).start()
        elif method == 'item/agentMessage/delta':
            self.ring.append({'type': 'update', 'replay': False, 'update': {
                'sessionUpdate': 'agent_message_chunk',
                'content': {'type': 'text', 'text': params.get('delta') or ''}}})
        elif method in ('item/started', 'item/completed'):
            item = params.get('item') or {}
            if item.get('type') not in ('agentMessage', 'userMessage', 'reasoning'):
                done = method == 'item/completed'
                self.ring.append({'type': 'update', 'replay': False, 'update': {
                    'sessionUpdate': 'tool_call_update' if done else 'tool_call',
                    'toolCallId': str(item.get('id') or ''),
                    'title': item.get('type') or 'tool',
                    'status': 'completed' if done else 'in_progress'}})
        elif method == 'thread/tokenUsage/updated':
            self.usage = params.get('tokenUsage') or params
        elif method == 'turn/completed':
            turn = params.get('turn') or {}
            if not turn.get('id') or turn.get('id') == self.turn_id:
                self.turn_id = None
            with self._lock:
                pending = self._turnDone
                self._turnDone = None
            if pending:
                event, box = pending
                err = turn.get('error')
                box['result'] = {
                    'stopReason': 'error' if err else 'end_turn',
                    'error': json.dumps(err, ensure_ascii=False)[:500] if err else '',
                    'usage': self.usage}
                event.set()
        elif obj.get('id') is not None:
            self._send({'jsonrpc': '2.0', 'id': obj.get('id'),
                        'error': {'code': -32601, 'message': 'method not found'}})

    def _handlePermission(self, params, req_id, method):
        request_id = str(req_id)
        title = (params.get('command') or params.get('reason')
                 or method.rsplit('/', 1)[0])
        if isinstance(title, list):
            title = ' '.join(str(x) for x in title)
        self.ring.append({
            'type': 'permission_request', 'requestId': request_id,
            'title': str(title)[:200], 'callId': str(params.get('itemId') or ''),
            'args': json.dumps(params, ensure_ascii=False)[:2000],
            'paths': self._approvalPaths(params),
            'options': [{'optionId': 'approved', 'name': '批准', 'kind': 'allow_once'},
                        {'optionId': 'denied', 'name': '拒绝', 'kind': 'reject_once'},
                        {'optionId': 'abort', 'name': '中止', 'kind': 'reject_once'}]})
        decision = {'value': None, 'closed': False, 'event': threading.Event()}
        with self._lock:
            self._decisions[req_id] = decision
        decision['event'].wait()
        with self._lock:
            self._decisions.pop(req_id, None)
        value = decision.get('value')
        self.last_active = nowMs()
        approved = value in ('approved', 'approve', 'allow-once', 'allow',
                             'allow_once', 'allow_always')
        aborted = value in ('abort', 'cancel', 'cancelled', 'canceled')
        self.ring.append({'type': 'permission_result', 'requestId': request_id,
                          'optionId': value or '',
                          'status': 'approved' if approved else 'denied'})
        if 'permissions' in method:
            result = {'permissions': params.get('permissions') or {} if approved else {}}
        else:
            result = {'decision': 'accept' if approved else
                      'cancel' if aborted else 'decline'}
        try:
            self._send({'jsonrpc': '2.0', 'id': req_id, 'result': result})
        except Exception:
            pass

    @staticmethod
    def _approvalPaths(params):
        paths = []
        for key in ('cwd', 'grantRoot', 'path', 'filePath'):
            if params.get(key):
                paths.append(str(params[key]))
        item = params.get('item') or {}
        all_changes = []
        for src in (params, item):
            for key in ('changes', 'fileChanges'):
                val = src.get(key)
                if isinstance(val, dict):
                    # dict 形态：{path: {...}} 或 {id: {path: ...}}
                    for k, v in val.items():
                        if isinstance(v, dict) and v.get('path'):
                            all_changes.append(v)
                        else:
                            all_changes.append({'path': k})
                elif val:
                    all_changes.extend(val)
        for change in all_changes:
            if isinstance(change, dict) and change.get('path'):
                paths.append(str(change['path']))
        perms = params.get('permissions') or {}
        for section in ('fileSystem', 'network'):
            sub = perms.get(section) or {}
            for key in ('read', 'write', 'paths'):
                for item in sub.get(key) or []:
                    paths.append(str(item))
        return sorted(set(paths))

    def _readStderr(self):
        try:
            for line in self.proc.stderr:
                self.stderr_lines.append(line.rstrip())
                if len(self.stderr_lines) > 200:
                    del self.stderr_lines[:100]
        except Exception:
            pass

    def _onExit(self):
        if self.dead:
            return
        self.dead = True
        self.running = False
        try:
            self.exit_code = self.proc.poll()
        except Exception:
            self.exit_code = -1
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
            turn = self._turnDone
            self._turnDone = None
        for fut in pending:
            if not fut.done():
                fut.set_exception(RuntimeError('codex app-server 进程已退出'))
        if turn:
            event, box = turn
            box['result'] = {'stopReason': 'error', 'error': 'codex 进程已退出'}
            event.set()
        self.ring.append({'type': 'exit', 'code': self.exit_code,
                          'stderr': '\n'.join(self.stderr_lines[-8:])})

    # ---- lifecycle ----
    def start(self, resume_session_id=None, mcp_servers=None):
        if mcp_servers:
            # 不静默丢：Codex 引擎暂不支持 hub 注入的 MCP（如 submit_result）
            raise RuntimeError(
                'codex 引擎暂不支持 mcpServers 注入（%d 项），拒绝静默丢弃'
                % len(mcp_servers))
        # --version 精确校验（fail-closed）
        try:
            ver = subprocess.run([self.codex_bin, '--version'],
                                 capture_output=True, text=True, timeout=20)
            if ver.returncode != 0:
                raise RuntimeError('codex --version 退出码 %s: %s'
                                   % (ver.returncode,
                                      (ver.stderr or ver.stdout or '')[:120]))
            ver_text = (ver.stdout or '') + (ver.stderr or '')
        except Exception as e:
            raise RuntimeError('codex --version 执行失败: %s' % e)
        m = re.search(r'(\d+)\.(\d+)\.(\d+)', ver_text)
        if not m or m.group(0) != PINNED_CODEX_VERSION:
            raise RuntimeError('codex 版本不符 fail-closed: %r (锁定 %s)'
                               % (ver_text.strip()[:80], PINNED_CODEX_VERSION))
        env = dict(os.environ)
        # CODEX_HOME 默认隔离（fail-closed）：不回落共享 ~/.codex
        home = env.get('CODEX_WORKER_HOME') or os.path.join(
            os.path.expanduser('~'), '.deskport', 'codex-home')
        os.makedirs(home, exist_ok=True)
        if not os.path.exists(os.path.join(home, 'auth.json')) \
                and not env.get('OPENAI_API_KEY'):
            raise RuntimeError(
                '隔离 CODEX_HOME 未预置登录态: %s（需运维在该目录完成 '
                'codex login 或配置 API Key；拒绝回落共享 home）' % home)
        env['CODEX_HOME'] = home
        self.proc = subprocess.Popen(
            [self.codex_bin, 'app-server', '--listen', 'stdio://'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8',
            errors='replace', bufsize=1, cwd=self.cwd, env=env,
            creationflags=CREATE_NO_WINDOW)
        threading.Thread(target=self._readLoop, daemon=True).start()
        threading.Thread(target=self._readStderr, daemon=True).start()
        try:
            return self._startHandshake(resume_session_id)
        except Exception:
            self.stop()   # 启动失败不泄漏子进程
            raise

    def _startHandshake(self, resume_session_id):
        init = self._request('initialize', {
            'clientInfo': {'name': 'deskport-agent-node', 'version': '1.0'},
            'capabilities': {'experimentalApi': False}}, timeout=20)
        user_agent = str(init.get('userAgent') or '')
        m = re.search(r'/(\d+\.\d+\.\d+)(?:\s|\(|$)', user_agent)
        if not m or m.group(1) != PINNED_CODEX_VERSION:
            self.stop()
            raise RuntimeError('codex 版本不符 fail-closed: %s (锁定 %s)'
                               % (user_agent, PINNED_CODEX_VERSION))
        self.agent_info = {'userAgent': user_agent, 'engine': 'codex'}
        sandbox, approval = self._policy()
        params = {'sandbox': sandbox, 'approvalPolicy': approval, 'cwd': self.cwd}
        if self.model:
            params['model'] = self.model
        if resume_session_id:
            started = self._request('thread/resume',
                                    dict(params, threadId=resume_session_id),
                                    timeout=60)
        else:
            started = self._request('thread/start', params, timeout=60)
        self.thread_id = (started.get('thread') or {}).get('id') or resume_session_id
        if not self.thread_id:
            raise RuntimeError('thread/start 未返回 thread id')
        self.kimi_session_id = self.thread_id
        if started.get('model'):
            self.model = started['model']
        threading.Thread(target=self._turnLoop, daemon=True).start()
        self.ring.append({'type': 'ready', 'kimiSessionId': self.thread_id,
                          'agentInfo': self.agent_info})
        return self.thread_id

    # ---- turns ----
    def _turnLoop(self):
        while not self.dead:
            item = None
            with self._lock:
                if self._turnQueue:
                    item = self._turnQueue.pop(0)
            if item is None:
                time.sleep(0.2)
                continue
            text, done_event, result_box = item
            self.running = True
            self.last_active = nowMs()
            turn_event, turn_box = threading.Event(), {}
            with self._lock:
                self._turnDone = (turn_event, turn_box)
            try:
                params = {'threadId': self.thread_id,
                          'input': [{'type': 'text', 'text': text}]}
                if self.model:
                    params['model'] = self.model
                if self.effort:
                    params['effort'] = self.effort
                sandbox, approval = self._policy()
                params['approvalPolicy'] = approval
                if sandbox == 'workspace-write':
                    params['sandboxPolicy'] = {
                        'type': 'workspaceWrite',
                        'writableRoots': [self.cwd], 'networkAccess': False}
                else:
                    params['sandboxPolicy'] = {'type': 'dangerFullAccess'}
                resp = self._request('turn/start', params, timeout=60)
                self.turn_id = (resp.get('turn') or {}).get('id')
                turn_event.wait()
                result = turn_box.get('result') or {'stopReason': 'end_turn'}
            except Exception as e:
                result = {'stopReason': 'error', 'error': str(e)[:500]}
            self.running = False
            self.last_active = nowMs()
            self.ring.append({'type': 'turn_end',
                              'stopReason': result.get('stopReason') or '',
                              'error': result.get('error') or ''})
            result_box['result'] = result
            if done_event:
                done_event.set()

    def enqueuePrompt(self, text):
        with self._lock:
            if self._turnQueue or self.running:
                return None
            done_event, result_box = threading.Event(), {}
            self._turnQueue.append((text, done_event, result_box))
        return done_event, result_box

    def submitDecision(self, req_id, option_id):
        if isinstance(option_id, dict):   # legacy schema: {optionId: ...}
            option_id = str(option_id.get('optionId')
                            or option_id.get('value') or '')
        if option_id not in ('approved', 'denied', 'abort',
                             'allow-once', 'allow', 'deny', 'cancel', '',
                             'allow_once', 'allow_always',
                             'reject_once', 'reject_always',
                             'cancelled', 'canceled', 'reject', 'approve'):
            return False
        with self._lock:
            decision = self._decisions.get(req_id)
            if decision is None:
                # ring 里的 requestId 是字符串，决策回传可能也是字符串
                for key, val in self._decisions.items():
                    if str(key) == str(req_id):
                        decision = val
                        break
        if not decision:
            return False
        decision['value'] = option_id or ''
        if not option_id:
            decision['closed'] = True
        decision['event'].set()
        return True

    def cancelTurn(self):
        if self.thread_id and self.turn_id:
            try:
                self._request('turn/interrupt',
                              {'threadId': self.thread_id, 'turnId': self.turn_id},
                              timeout=10)
            except Exception:
                pass

    def setMode(self, mode):
        if mode not in ('auto', 'manual'):
            raise RuntimeError('codex 引擎不支持 mode: %r' % mode)
        self.mode = mode   # 下一 turn 的 sandboxPolicy/approvalPolicy 生效
        return {'mode': mode, 'applied': 'next_turn'}

    def stop(self):
        self.dead = True
        with self._lock:
            pending = list(self._decisions.values())
        for decision in pending:
            decision['closed'] = True
            decision['event'].set()
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                self.proc.kill()
        except Exception:
            pass

    def meta(self):
        return {'sid': self.sid, 'cwd': self.cwd, 'mode': self.mode,
                'title': self.title, 'model': self.model, 'engine': 'codex',
                'kimiSessionId': self.kimi_session_id,
                'createdAt': self.created_at, 'running': self.running,
                'dead': self.dead, 'exitCode': self.exit_code,
                'seq': self.ring.seq(), 'lastActive': self.last_active}
