# -*- coding: utf-8 -*-
"""agent node 前端（批次 NODE-SPLIT）：会话注册表 + 入口。

拆分动机与设计见 docs/plan/node-process-split.md：node_front（本文件）=
会话登记与语义；worker_pool = worker 进程机制；front_http = 对 hub 的
HTTP 面（与旧单进程逐字节一致）；worker_main = 一会话一进程的运行时。
合起来：front 重启不杀 worker（web 重启不断事件水位）；worker 崩只死
一个任务的一轮；升级走停车回收协议（§7.1）。纯标准库；本地/远程/联邦
同一份代码（节点等价 §12）。
"""
import json
import os
import threading
import time
import uuid

from acp_session import nowMs
import front_http
from mcp_submit import localMcpServers as _localMcpServers
from worker_pool import WorkerPool, createFailureMessage, resolveAdoption, handleCreateFailure
_CreateHandle = front_http.CreateHandle   # create() 返回形状（HTTP 契约）

class WorkerRegistry:
    """会话注册表：sessions.json（旧格式兼容）+ 活 worker 定位（委托 pool）。

    worker detached：front 重启后扫描 + ping 贴回（§4）。锁纪律：_save()
    自己拿锁，持锁 section 不得调它（非重入锁）。
    """

    def __init__(self, kimi_bin, data_dir, port=0, token=''):
        self.kimi_bin = kimi_bin
        self.data_dir = data_dir
        self.port = int(port or 0)        # front 自己的端口：MCP 改写用
        self.token = str(token or '')     # front 的令牌：MCP 改写注入
        os.makedirs(self.data_dir, exist_ok=True)
        self.started_at = nowMs()
        self.pool = WorkerPool(kimi_bin, data_dir)
        self._lock = threading.Lock()
        self._sessions = {}
        self._load()

    def uptime(self):
        return nowMs() - self.started_at

    # ---- 门面转发（HTTP 层只跟注册表说话，pool 是实现细节） ----
    # front_http 契约锚在注册表上；拆出 WorkerPool 后不转发，HTTP 层调到的
    # 是不存在的方法（实测：AttributeError 被 _proxy 的 except 吞成 410）。

    def readPort(self, sid):
        return self.pool.readPort(sid)

    def workerRequest(self, sid, method, suffix, body=None, timeout=30):
        return self.pool.workerRequest(sid, method, suffix, body, timeout)

    def workerAlive(self, sid):
        return self.pool.workerAlive(sid)

    # ---- 持久化（旧格式逐字段兼容，新增 worker 定位块） ----

    def _storePath(self):
        return os.path.join(self.data_dir, 'sessions.json')

    def _load(self):
        try:
            with open(self._storePath(), 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict) or not item.get('kimiSessionId'):
                continue
            sid = str(item.get('sid') or uuid.uuid4().hex[:12])
            self._sessions[sid] = self._entry(item, sid)

    def adoptLiveWorkers(self):
        """front 启动贴回活 worker（设计稿 §4，拆分生命线的另一半）。

        条目载入时全是 husk；逐个 ping，通的翻活——front 重启因此不丢
        会话（hub 重连、create 复用都认它）；不通的保持 husk 等下次
        resume。
        """
        revived = 0
        for sid, s in list(self._sessions.items()):
            if not s.get('archived'):
                continue
            info = self.pool.readPort(sid)
            if not info or not info.get('port'):
                continue
            try:
                status, meta = self.pool.workerRequest(sid, 'GET', '/meta',
                                                       timeout=5)
            except Exception:
                continue
            if status != 200:
                continue
            s['archived'] = False
            s['dead'] = bool(meta.get('dead'))
            s['running'] = bool(meta.get('running'))
            s['seq'] = int(meta.get('seq') or 0)
            s['lastActive'] = int(meta.get('lastActive') or s['lastActive'])
            s['exitCode'] = meta.get('exitCode')
            if meta.get('engine'):
                s['engine'] = str(meta['engine'])
            revived += 1
        if revived:
            self._save()
        return revived

    @staticmethod
    def _entry(item, sid):
        return {'sid': sid, 'cwd': item.get('cwd') or os.path.expanduser('~'),
                'mode': item.get('mode') or 'auto', 'title': item.get('title') or '',
                'model': str(item.get('model') or ''),
                'engine': str(item.get('engine') or 'kimi'),
                'kimiSessionId': item.get('kimiSessionId'),
                'mcpKey': item.get('mcpKey') or sid,
                'mcpToken': item.get('mcpToken') or '',
                'createdAt': item.get('createdAt') or nowMs(),
                'lastActive': item.get('lastActive') or nowMs(),
                'running': False, 'dead': True, 'exitCode': None,
                'seq': 0, 'archived': True,
                'worker': item.get('worker') or None}

    def _save(self):
        with self._lock:
            items = [dict(s) for s in self._sessions.values()]
        tmp = self._storePath() + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(items, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self._storePath())
        except OSError:
            pass

    # ---- 对外语义（与旧 SessionManager 同构） ----

    def _takePendingResults(self, kimi_session_id):
        """接手同一 kimi 会话时捡回旧 sid 落盘的结果（worker 先死没送到的）。

        worker 提交写 <sid>.result.json，经 SSE 送到 hub 后不删（删的时机
        只能是"被消费"）；换手新 worker 时按 kimiSessionId 匹配一次性捡走，
        随 create 响应交回 hub 补交。匹配不上的由 pruneLoop 兜底。
        """
        if not kimi_session_id:
            return []
        wdir = os.path.join(self.data_dir, 'workers')
        out = []
        try:
            names = os.listdir(wdir)
        except OSError:
            return []
        for name in names:
            if not name.endswith('.result.json'):
                continue
            try:
                with open(os.path.join(wdir, name), 'r', encoding='utf-8') as f:
                    item = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(item, dict) \
                    or item.get('kimiSessionId') != kimi_session_id:
                continue
            out.append(item)
            try:
                os.remove(os.path.join(wdir, name))
            except OSError:
                pass
        return out

    def create(self, cwd, mode, title, resume_session_id=None, model='',
               kimi_session_id='', fork=True, mcp_servers=None, effort='',
               expects='', engine=None):
        if resume_session_id:
            # 复用分支：锁内只取候选，探活与 /meta 在锁外做（worker 卡死不能拖住整个注册表）
            with self._lock:
                cand = None
                for s in self._sessions.values():
                    if s.get('kimiSessionId') == resume_session_id \
                            and not s.get('archived'):
                        cand = s['sid']
                        break
            if cand:
                cand_engine = ''
                with self._lock:
                    cand_entry = self._sessions.get(cand) or {}
                    cand_engine = str(cand_entry.get('engine') or '')
                if engine is not None and cand_engine \
                        and str(engine).strip().lower() != cand_engine:
                    raise RuntimeError(
                        'resume engine 不一致: 原会话 %s，请求 %s'
                        % (cand_engine, engine))
                if self.pool.workerAlive(cand):
                    _status, meta = self.pool.workerRequest(
                        cand, 'GET', '/meta', timeout=10)
                    with self._lock:
                        s = self._sessions.get(cand)
                        kid = s['kimiSessionId'] if s is not None else None
                        if s is not None:
                            s['lastActive'] = nowMs()
                    if kid:
                        if meta.get('running'):
                            raise RuntimeError(
                                '会话正在执行中，不能接管（in use）：先结束或杀掉再续接')
                        # 复用也捡一次落盘结果：hub 重启重接时 attachSeq 之前
                        # 的 ring 事件不重送，文件副本是唯一补救（hub 按 rid 去重）
                        return _CreateHandle(
                            cand, kid, int(meta.get('attachSeq') or 0),
                            int(meta.get('replayCount') or 0),
                            self._takePendingResults(kid))
                else:
                    # 已死：就地转 husk（_save 自己拿锁，持锁调会死锁）
                    with self._lock:
                        s = self._sessions.get(cand)
                        stale = s is not None and not s.get('archived')
                        if stale:
                            s['dead'] = True
                            s['running'] = False
                            s['archived'] = True
                    if stale:
                        self._save()
        # resume 时未指定 engine 则继承原会话 engine，防 codex thread
        # 被 kimi 引擎接管；显式指定与原会话不一致直接报错
        existing_engine = ''
        resume_kid = kimi_session_id or resume_session_id
        if resume_kid:
            for s0 in self._sessions.values():
                if s0.get('kimiSessionId') == resume_kid:
                    existing_engine = str(s0.get('engine') or '')
                    break
        if engine is None:
            engine = existing_engine or 'kimi'
        engine = str(engine).strip().lower()
        if engine not in ('kimi', 'codex'):
            raise RuntimeError('不支持的 engine: %s' % engine)
        if existing_engine and engine != existing_engine:
            raise RuntimeError('resume engine 不一致: 原会话 %s，请求 %s'
                               % (existing_engine, engine))
        sid = uuid.uuid4().hex[:12]
        # MCP URL 键对同一 kimi 会话稳定：换 worker 不换 URL（反馈 2fe63903：URL 变即丢 submit_result）
        mcp_key, mcp_token = sid, uuid.uuid4().hex
        if kimi_session_id or resume_session_id:
            for s in self._sessions.values():
                if s.get('kimiSessionId') == (kimi_session_id or resume_session_id):
                    mcp_key, mcp_token = s['sid'], s.get('mcpToken') or ''
                    break
        adopt_kid, adopt_fork, fork_source, reused_fork = resolveAdoption(
            self.pool, resume_session_id, kimi_session_id, fork)
        spec = {'sid': sid, 'cwd': cwd, 'mode': mode, 'title': title,
                'engine': str(engine or 'kimi').strip().lower(),
                'model': model, 'effort': str(effort or '').strip(),
                'kimiSessionId': adopt_kid,
                'fork': adopt_fork,
                'httpToken': uuid.uuid4().hex, 'expects': str(expects or '').strip(),
                'mcpServers': _localMcpServers(mcp_servers, mcp_key, self.port,
                                               self.token, mcp_token)}
        if spec['expects'] and mcp_servers \
                and not any(isinstance(e, dict)
                            and str(e.get('url') or '').endswith('/mcp')
                            for e in spec['mcpServers']):
            # 注入了 expects 却没有可改写的 deskport 条目（hub 注入形状变了）：
            # kimi 会静默拿到没有 submit_result 的会话——打印醒目告警，别让
            # 「每轮 0 工具」再跑满一天（反馈 2f76dbd2/cac16aef）
            print('[agent-node] WARN：任务 expects=%s 但注入的 mcpServers 里'
                  '没有可改写的 deskport 条目（%s 项）——执行方将没有 '
                  'submit_result，请检查 hub 的 task_result_mcp.mcpServersFor'
                  % (spec['expects'], len(mcp_servers or [])), flush=True)
        proc = self.pool.spawnWorker(sid, spec)
        ok, payload = self.pool.waitWorkerReady(sid)
        if not ok:
            remnant = handleCreateFailure(self.pool, sid, payload, fork_source, reused_fork)
            raise RuntimeError(createFailureMessage(
                payload, fork_path=bool(fork_source), remnant=remnant))
        if fork_source and reused_fork:
            self.pool.clearResidualFork(fork_source, reused_fork)
        self.pool.removeForkArtifact(sid)
        port = self.pool.readPort(sid) or {}
        entry = {'sid': sid, 'cwd': cwd, 'mode': mode, 'title': title,
                 'engine': str(engine or 'kimi').strip().lower(),
                 'model': model, 'kimiSessionId': payload.get('kimiSessionId'),
                 'mcpKey': mcp_key, 'mcpToken': mcp_token,
                 'createdAt': nowMs(), 'lastActive': nowMs(),
                 'running': False, 'dead': False, 'exitCode': None,
                 'seq': 0, 'archived': False,
                 'worker': {'port': port.get('port'), 'pid': proc.pid,
                            'codeStamp': port.get('codeStamp')}}
        with self._lock:
            self._sessions[sid] = entry
        self._save()
        return _CreateHandle(sid, entry['kimiSessionId'],
                             int(payload.get('attachSeq') or 0),
                             int(payload.get('replayCount') or 0),
                             [] if fork else self._takePendingResults(kimi_session_id))

    def list(self):
        out = []
        with self._lock:
            entries = list(self._sessions.values())
        for s in entries:
            if s.get('archived') or not self.pool.workerAlive(s['sid']):
                if not s.get('archived') and not s.get('dead'):
                    s['dead'] = True
                    s['running'] = False
                    self._save()
                out.append(self._metaOf(s))
                continue
            try:
                _st, meta = self.pool.workerRequest(s['sid'], 'GET', '/meta',
                                                    timeout=8)
                s.update(running=bool(meta.get('running')),
                         dead=bool(meta.get('dead')), seq=int(meta.get('seq') or 0),
                         lastActive=int(meta.get('lastActive') or s['lastActive']),
                         exitCode=meta.get('exitCode'), mode=meta.get('mode') or s.get('mode'))
            except Exception:
                pass
            out.append(self._metaOf(s))
        return sorted(out, key=lambda x: -x.get('createdAt', 0))

    @staticmethod
    def _metaOf(s):
        return {k: s.get(k) for k in
                ('sid', 'cwd', 'mode', 'title', 'model', 'kimiSessionId',
                 'createdAt', 'lastActive', 'running', 'dead', 'exitCode',
                 'seq', 'archived', 'mcpKey', 'mcpToken', 'engine')}

    def get(self, sid):
        with self._lock:
            s = self._sessions.get(str(sid or ''))
            return dict(s) if s else None

    def deleteByAny(self, sidOrKimiId):
        wanted = str(sidOrKimiId or '')
        with self._lock:
            target = None
            if wanted in self._sessions:
                target = wanted
            else:
                for sid, s in self._sessions.items():
                    if s.get('kimiSessionId') == wanted:
                        target = sid
                        break
            if target is None:
                return False
            self._sessions.pop(target, None)
        self.pool.killWorker(target)
        self._save()
        return True

    def markDead(self, sid):
        with self._lock:
            s = self._sessions.get(str(sid or ''))
            changed = s is not None and not s.get('dead')
            if changed:
                s.update(dead=True, running=False, archived=True)
        if changed:
            self._save()

    def pruneLoop(self):
        """每分钟：活 worker 失联 → 标记死亡；清无登记 sid 的残留。

        .result.json 只被 _takePendingResults 消费（换手补交）或这里清残留；
        已知 sid 的一直留着（"提交过 hub 还没消化"的唯一副本）。"""
        while True:
            time.sleep(60)
            try:
                wdir = os.path.join(self.data_dir, 'workers')
                for name in os.listdir(wdir):
                    if not name.endswith('.port'):
                        continue
                    sid = name[:-5]
                    with self._lock:
                        known = sid in self._sessions
                    if not known:      # front 崩在 create 中途留下的孤儿：杀并清文件
                        info = self.pool.readPort(sid) or {}
                        art = self.pool.readForkArtifact(sid) or {}
                        if art.get('source') and art.get('forkedSessionId'):
                            self.pool.recordFailedFork(
                                art['source'], art['forkedSessionId'])
                        self.pool.killByPid(info.get('pid'))
                        for suffix in ('.port', '.spec.json', '.result.json', '.fork.json'):
                            try:
                                os.remove(os.path.join(wdir, sid + suffix))
                            except OSError:
                                pass
                        continue
                    if not self.pool.workerAlive(sid):
                        self.markDead(sid)
            except Exception:
                pass

    def workersSummary(self):
        with self._lock:
            entries = [s for s in self._sessions.values() if not s.get('archived')]
        stamps = {}
        alive = 0
        for s in entries:
            info = self.pool.readPort(s['sid'])
            if info and info.get('port'):
                try:
                    st, _ = self.pool.workerRequest(s['sid'], 'GET', '/health',
                                                    timeout=3)
                    if st == 200:
                        alive += 1
                        stamp = str(info.get('codeStamp') or '?')
                        stamps[stamp] = stamps.get(stamp, 0) + 1
                except Exception:
                    pass
        return {'total': len(entries), 'alive': alive, 'codeStamps': stamps}


def run(kimi_bin, data_dir, port, token, prober=None):
    """front 主循环：装配注册表与 HTTP 层，起服务与巡检线程。

    SIGTERM 只退 front 自己——worker 是 detached，必须活过 front 重启
    （拆分生命线）。
    """
    from http.server import ThreadingHTTPServer
    manager = WorkerRegistry(kimi_bin, data_dir, port, token)
    revived = manager.adoptLiveWorkers()
    if revived:
        print('[agent-node] adopted %d live worker(s) after restart' % revived,
              flush=True)
    front_http.bind(manager, token, prober)
    threading.Thread(target=manager.pruneLoop, daemon=True).start()
    server = ThreadingHTTPServer(('0.0.0.0', port), front_http.Handler)
    server.daemon_threads = True
    print('[agent-node] front listening on 0.0.0.0:%d kimi=%s data=%s'
          % (port, kimi_bin, data_dir), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
