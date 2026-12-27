# -*- coding: utf-8 -*-
"""联邦 WS 成员面客户端: 主动出站连 Hub, 心跳/重连/对账, 指令本地复核。

成员不需要入站可见性。收到 Hub 指令先按本机共享范围声明复核
(check_command), 再分发给本地 handler; 未知 type 回 unsupported。
"""
import json
import random
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import config
from modules import events
from modules.federation import crypto as fc, report as federation_report
from modules.federation.ws import (HEARTBEAT_SEC, PROTOCOL_VERSION,
                                   hello_signed_bytes,
                                   RevocationStore, check_command,
                                   load_identity, normalize_scope,
                                   save_identity, verify_frame)

_CAPABILITY_OF = {'task.create': ('tasks', 'write'),
                  'task.prompt': ('tasks', 'write'),
                  'task.cancel': ('tasks', 'write'),
                  'task.call': ('tasks', 'write'),
                  'exec.run': ('exec', 'write'),
                  'file.call': ('files', 'read'),
                  'file.list': ('files', 'read'),
                  'file.read': ('files', 'read'),
                  'file.write': ('files', 'write'),
                  'update.offer': ('update', 'read')}
# 耗时 handler (exec 可跑数分钟/建任务/拉包应用): 线程池异步执行回包,
# 不能堵 recv 循环 (否则 pong/revoke/其它指令全排队到它结束, P0-3)
_SLOW_TYPES = frozenset({'exec.run', 'task.create', 'task.call', 'file.call',
                         'update.offer'})
# pong 超时 (Gemini P1-2): ping 发出后这么久没等到 pong 判定半开死
# 连接 (NAT 静默断), 主动关 ws 触发 run_forever 重连; 缺省 1.5 个心跳
PONG_TIMEOUT_SEC = HEARTBEAT_SEC * 1.5
# 已见 nonce 上限 (P2-2): 帧 ts 窗口 600s 内合法帧远不及此数;
# 超限 LRU 淘汰最旧 (其 ts 早已出窗, 重放仍被时间窗拦)。
SEEN_NONCE_CAP = 4096


def _health_report():
    """更新后健康自检回报: 当前 build + fed_apply 落盘状态 (done/rolled-back)。
    Hub 据此对账推送状态; 读不到也不拦握手。"""
    report = {'health': 'ok'}
    try:
        import modules.meta as meta
        report.update(meta.versionFields())
    except Exception:
        pass
    try:
        from modules import update_notes
        st = update_notes.readStatus()
        report['updateState'] = str(st.get('state') or '')
        report['updateBuild'] = str(st.get('build') or '')
        report['message'] = str(st.get('message') or '')[:200]
    except Exception:
        pass
    return report


class FederationClient:
    def __init__(self, hub_base, member_id, name, scope=None, handlers=None,
                 connect=None, pinned_public=None, report_provider=None):
        self.hub_base = hub_base.rstrip('/')
        self.member_id = member_id
        self.name = name
        self.scope = normalize_scope(scope)
        self.handlers = handlers or {}
        self._connect = connect          # callable(url) -> ws (send/recv/close)
        self.revocations = RevocationStore(
            config.statePath('federation-revocations-member.json'))
        self._stop = threading.Event()
        self._ws = None
        self._send_lock = threading.Lock()
        self._pinned = pinned_public
        self._seen_nonces = {}      # nonce -> expire (防重放, 插入序=LRU)
        self._pool = None           # 耗时 handler 线程池 (懒建)
        self._pool_lock = threading.Lock()
        self.heartbeat_sec = HEARTBEAT_SEC
        self.pong_timeout_sec = PONG_TIMEOUT_SEC
        self._ping_sent_at = 0.0    # 最近 ping 发出时刻 (0=无待回 pong)
        # 观测上报 (summary+nodes): hello 首份 + 每 report_every 个
        # 心跳周期帧 nodes.report 刷新; provider 可注入 (测试)
        self._report_provider = report_provider or \
            federation_report.collect_report
        self.report_every = 3
        self._heartbeat_ticks = 0
        self.instance_id = 'inst-' + secrets.token_hex(4)
        self._last_bye_reason = ''
        self._last_bye_retry_after = 0.0

    def _observation(self):
        try:
            report = self._report_provider(self.scope)
        except Exception:   # 观测采集失败不拦握手/心跳
            return {}
        return report if isinstance(report, dict) else {}

    # ------------------------------------------------------------ 握手
    def hello_frame(self, challenge=''):
        ident = load_identity()
        payload = {'protocol': PROTOCOL_VERSION, 'memberId': self.member_id,
                   'name': self.name, 'challenge': challenge,
                   'instanceId': self.instance_id,
                   'ts': int(time.time()), 'scope': self.scope,
                   # summary/nodes 在既有 report 内: 签名材料兼容旧成员/
                   # 旧 Hub (report 已纳入签名, 未知键忽略)
                   'report': dict(_health_report(), **self._observation())}
        payload['signature'] = fc.b64u(fc.sign(
            fc.b64u_decode(ident['seed']), hello_signed_bytes(payload)))
        return {'id': 'hello-' + secrets.token_hex(4), 'type': 'hello',
                'payload': payload}

    def _send(self, frame, ws=None):
        # ws 显式传入时回包绑定收到指令的那条连接: 断线重连后旧指令的
        # 结果不能串到新连接上 (replyTo 只在旧连接的 pending 里)
        with self._send_lock:
            (ws or self._ws).send(json.dumps(frame, ensure_ascii=False))

    def handle_frame(self, frame):
        """同步处理 Hub 下发帧 (验签+授权+执行); 会话循环对耗时类型走
        线程池异步版, 见 _dispatch。"""
        prepared = self._prepare(frame)
        return self._execute(prepared) if isinstance(prepared, tuple) \
            else prepared

    def _prepare(self, frame):
        """验签/防重放/吊销与 scope 复核 (同步, 在 recv 线程做, 保证
        revoke 等控制帧与指令的先后语义); 可执行时返回
        (type, id, handler, payload, actor), 否则直接返回回包/None。
        验 Hub 签名失败抛错断连 (P0-1)。"""
        pinned = self._pinned or load_identity().get('pinnedHubPublic')
        ok, why = verify_frame(frame, pinned)
        if not ok:
            events.log('federation.ws', self.hub_base, 'deny',
                       '下行帧验签失败: %s' % why, '')
            raise ConnectionError('Hub 帧验签失败: %s' % why)
        now = time.time()
        self._seen_nonces = {n: e for n, e in self._seen_nonces.items()
                             if e > now}
        if frame['nonce'] in self._seen_nonces:
            raise ConnectionError('Hub 帧 nonce 重放')
        self._seen_nonces[frame['nonce']] = now + 600
        while len(self._seen_nonces) > SEEN_NONCE_CAP:
            self._seen_nonces.pop(next(iter(self._seen_nonces)))
        ftype = frame.get('type') or ''
        if ftype == 'welcome':
            rev = (frame.get('payload') or {}).get('revocations')
            if rev:
                self.revocations.apply(rev)
            return None
        if ftype == 'revoke.update':
            self.revocations.apply(frame.get('payload') or {})
            return None
        if ftype == 'pong':
            self._ping_sent_at = 0.0    # 心跳确认: 连接活着
            return None
        if ftype == 'bye':
            bp = frame.get('payload') or {}
            self._last_bye_reason = str(bp.get('reason') or '')
            try:
                self._last_bye_retry_after = max(0.0, float(bp.get('retryAfterSec') or 0.0))
            except (TypeError, ValueError):
                self._last_bye_retry_after = 0.0
            events.log('federation.ws', self.hub_base, 'warn',
                       '收到 Hub bye reason=%s replaceReason=%s retryAfter=%.1fs'
                       % (self._last_bye_reason, bp.get('replaceReason') or '', self._last_bye_retry_after), '')
            return None
        actor = frame.get('actor') or ''
        if not actor or self.revocations.is_revoked({'actor': actor}):
            return {'type': 'error', 'replyTo': frame.get('id'),
                    'payload': {'code': 403, 'error': 'actor 缺失或已被吊销'}}
        cap = _CAPABILITY_OF.get(ftype)
        if cap:
            need = cap[1]
            if ftype == 'task.call':
                # 按 method 分档 (Gemini P0-1): GET 只读镜像只需 tasks
                # read, POST (审批/续聊/取消等) 才要 write; method 缺省
                # 与成员 handler 同口径按 GET, 其余一律按写 fail-closed。
                method = str((frame.get('payload') or {}).get('method')
                             or 'GET').upper()
                need = 'read' if method == 'GET' else 'write'
            ok, why = check_command(self.scope, actor, cap[0], need)
            if not ok:
                events.log('federation.ws', actor, 'deny',
                           '%s %s' % (ftype, why), '')
                return {'type': 'error', 'replyTo': frame.get('id'),
                        'payload': {'code': 403, 'error': why}}
        handler = self.handlers.get(ftype)
        if handler is None:
            return {'type': 'error', 'replyTo': frame.get('id'),
                    'payload': {'code': 'unsupported', 'type': ftype}}
        return (ftype, frame.get('id'), handler,
                frame.get('payload') or {}, actor)

    def _execute(self, prepared):
        ftype, frame_id, handler, payload, actor = prepared
        try:
            result = handler(payload, actor)
        except Exception as exc:  # noqa: BLE001 handler 崩不许断连
            events.log('federation.ws', actor, 'fail',
                       '%s handler 异常: %s' % (ftype, exc), '')
            return {'type': 'error', 'replyTo': frame_id,
                    'payload': {'code': 500, 'error': '成员执行失败: %s' % exc}}
        return {'type': ftype + '.result', 'replyTo': frame_id,
                'payload': result}

    def _dispatch(self, prepared, ws):
        """耗时 handler 丢线程池, 完成后再回包; recv 循环立即继续收
        pong/revoke/其它指令。回包失败 (连接已断) 只记日志: Hub 侧
        pending 已由断连唤醒, 结果无处可送。"""
        with self._pool_lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=8, thread_name_prefix='fed-handler')
            pool = self._pool
        try:
            pool.submit(self._run_slow, prepared, ws)
        except RuntimeError:    # stop() 已关池: 不再执行新指令
            events.log('federation.ws', prepared[4], 'warn',
                       '%s 客户端已停止, 指令丢弃' % prepared[0], '')

    def _run_slow(self, prepared, ws):
        reply = self._execute(prepared)
        try:
            self._send(reply, ws)
        except Exception as exc:  # noqa: BLE001 断线后回包无处可送
            events.log('federation.ws', prepared[4], 'warn',
                       '%s 回包失败 (连接已断): %s' % (prepared[0], exc), '')

    # ------------------------------------------------------------ 主循环
    def run_forever(self):
        backoff = 1.0
        while not self._stop.is_set():
            started = time.time()
            self._last_bye_reason, self._last_bye_retry_after = '', 0.0
            try:
                self._session()
                if time.time() - started > 30 and self._last_bye_reason != 'replaced':
                    backoff = 1.0
            except Exception as exc:  # noqa: BLE001 断线自愈
                events.log('federation.ws', self.hub_base, 'warn',
                           '连接中断: %s' % exc, '')
            if self._last_bye_reason == 'replaced' or self._last_bye_retry_after > 0:
                base_wait = max(5.0, self._last_bye_retry_after, min(backoff, 60.0))
                delay = min(base_wait, 60.0) * (0.8 + 0.4 * random.random())
            else:
                delay = min(backoff, 60.0) * (0.5 + random.random())
            self._stop.wait(delay)
            backoff = min(backoff * 2, 60.0)

    def _session(self):
        connect = self._connect or _default_connect
        scheme = 'wss://' if self.hub_base.startswith('https://') else 'ws://'
        url = scheme + self.hub_base.split('://', 1)[1] + '/api/federation/ws'
        ws = connect(url)
        self._ws = ws
        try:
            first = json.loads(ws.recv() or '{}')
            challenge = (first.get('payload') or {}).get('challenge') or ''
            self._send(self.hello_frame(challenge), ws)
            threading.Thread(target=self._heartbeat, args=(ws,),
                             daemon=True).start()
            while not self._stop.is_set():
                raw = ws.recv()
                if raw is None:
                    break
                prepared = self._prepare(json.loads(raw))
                if isinstance(prepared, tuple) \
                        and prepared[0] in _SLOW_TYPES:
                    self._dispatch(prepared, ws)   # 异步回包, 不堵 recv
                    continue
                reply = self._execute(prepared) \
                    if isinstance(prepared, tuple) else prepared
                if reply is not None:
                    self._send(reply, ws)
        finally:
            try:
                ws.close()
            except Exception:
                pass
            if self._ws is ws:
                self._ws = None

    def _heartbeat(self, ws):
        self._ping_sent_at = 0.0
        while not self._stop.is_set() and self._ws is ws:
            self._stop.wait(self.heartbeat_sec)
            if self._ws is not ws:      # 本连接已结束/被新连接取代
                return
            if self._ping_sent_at and \
                    time.time() - self._ping_sent_at > self.pong_timeout_sec:
                # 半开死连接: recv 还堵着但 Hub 早没了, 关 ws 让
                # _session 退出走 run_forever 退避重连
                events.log('federation.ws', self.hub_base, 'warn',
                           'pong 超时 %.0fs, 断连重连' % self.pong_timeout_sec,
                           '')
                try:
                    ws.close()
                except Exception:
                    pass
                return
            try:
                self._send({'id': 'ping-' + secrets.token_hex(4),
                            'type': 'ping', 'payload': {}}, ws)
                if not self._ping_sent_at:
                    self._ping_sent_at = time.time()
            except Exception:
                return
            self._heartbeat_ticks += 1
            if self._heartbeat_ticks % max(1, self.report_every) == 0:
                # 周期观测帧: 采集可能慢 (服务探测), 独立线程不堵心跳
                threading.Thread(target=self._send_report, args=(ws,),
                                 daemon=True).start()

    def _send_report(self, ws):
        report = self._observation()
        if not report or self._ws is not ws:
            return
        try:
            self._send({'id': 'report-' + secrets.token_hex(4),
                        'type': 'nodes.report', 'payload': report}, ws)
        except Exception:
            pass    # 连接已断: 下次 hello 带首份, 不必重试

    def stop(self):
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
        with self._pool_lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


class _SimpleWsAdapter:
    """simple-websocket (正式依赖) 适配 send/recv/close 接口。"""

    def __init__(self, url):
        from simple_websocket import Client
        self._ws = Client.connect(url, max_message_size=1048576)

    def send(self, text):
        self._ws.send(text)

    def recv(self):
        data = self._ws.receive()
        return data.decode('utf-8') if isinstance(data, bytes) else data

    def close(self):
        self._ws.close()


def _default_connect(url):
    return _SimpleWsAdapter(url)


def pin_hub_public(public_b64, member_id):
    """加入时钉扎 Hub 公钥与本机 memberId。"""
    ident = load_identity()
    ident['pinnedHubPublic'] = public_b64
    ident['memberId'] = member_id
    save_identity(ident)
