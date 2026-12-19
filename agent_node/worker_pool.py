# -*- coding: utf-8 -*-
"""agent node 的 worker 进程池（批次 NODE-SPLIT）：进程机制与通信。

一个变化理由：worker 进程怎么起、怎么等就绪、怎么探活、怎么通信、怎么清理。
会话登记与语义在 node_front.WorkerRegistry（另一个变化理由）。端口文件
（<data>/workers/<sid>.port）是定位契约，front 重启后据此贴回活 worker。

detached 是拆分的生命线：front 退出绝不能带走 worker。纯标准库。
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
# 等 worker 就绪的上限（含 fork + session/load + initialize 全程）：
# 内部 session/load 允许 90s、kimi fork 允许 120s、initialize 20s，再留 10s
# 余量 → 240s；必须大于内部合法加载上限，否则外层会先杀掉仍在合法加载的
# worker（反馈 3e620007：163MB 会话 60s 被外层掐死）。hub 的 HTTP 超时 300s
# 仍大于本预算。
CREATE_LOAD_TIMEOUT_SEC = 240


class WorkerPool:
    """worker 进程的生死与回环通信；不持有任何会话状态。"""

    def __init__(self, kimi_bin, data_dir):
        self.kimi_bin = kimi_bin
        self.data_dir = data_dir

    # ---- 定位 ----

    def _workersDir(self):
        d = os.path.join(self.data_dir, 'workers')
        os.makedirs(d, exist_ok=True)
        return d

    def _specPath(self, sid):
        return os.path.join(self._workersDir(), sid + '.spec.json')

    def _portPath(self, sid):
        return os.path.join(self._workersDir(), sid + '.port')

    def readPort(self, sid):
        try:
            with open(self._portPath(sid), 'r', encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _forkArtifactPath(self, sid):
        return os.path.join(self._workersDir(), sid + '.fork.json')

    def readForkArtifact(self, sid):
        """worker fork 成功后写的产物（源会话与副本 id），失败/超时时 front 读。"""
        try:
            with open(self._forkArtifactPath(sid), encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def removeForkArtifact(self, sid):
        try:
            os.remove(self._forkArtifactPath(sid))
        except OSError:
            pass

    # ---- 失败 fork 副本残留（kimi CLI 无删除命令，只登记复用，不碰原会话） ----

    def _residualPath(self):
        return os.path.join(self.data_dir, 'residual_forks.json')

    def _loadResidual(self):
        try:
            with open(self._residualPath(), encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _saveResidual(self, data):
        tmp = self._residualPath() + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self._residualPath())
        except OSError:
            pass

    def reuseResidualFork(self, source):
        """上次失败创建的 fork 副本（有则复用，保证重试不叠加副本）。"""
        if not source:
            return ''
        return str(self._loadResidual().get(str(source)) or '')

    def recordFailedFork(self, source, forked):
        """登记失败残留副本并打日志（不删除原会话，也不假设 kimi 可删副本）。"""
        if not source or not forked or str(source) == str(forked):
            return
        data = self._loadResidual()
        data[str(source)] = str(forked)
        self._saveResidual(data)
        print('[agent-node] WARN 创建失败残留 fork 会话 %s（原会话 %s）：'
              'kimi CLI 无删除命令，已登记供下次接手复用'
              % (forked, source), flush=True)

    def clearResidualFork(self, source, forked=''):
        data = self._loadResidual()
        key = str(source or '')
        if key in data and (not forked or data.get(key) == str(forked)):
            data.pop(key, None)
            self._saveResidual(data)

    # ---- 通信 ----

    def pendingSpec(self, sid):
        """worker 已起但 front 还没登记时读 spec（MCP 初始化 race，
        反馈 54a64712：kimi 在 waitWorkerReady 返回前就连接 /mcp）。"""
        try:
            with open(self._specPath(sid), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def workerRequest(self, sid, method, suffix, body=None, timeout=30):
        """向 worker 发一次请求；返回 (status, payload)。连不上抛异常由调用方映射。"""
        info = self.readPort(sid)
        if not info or not info.get('port'):
            raise OSError('worker 端口文件缺失: %s' % sid)
        url = 'http://127.0.0.1:%d%s' % (int(info['port']), suffix)
        data = json.dumps(body, ensure_ascii=False).encode('utf-8') \
            if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if info.get('httpToken'):
            req.add_header('X-Worker-Token', info['httpToken'])
        if data is not None:
            req.add_header('Content-Type', 'application/json')
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode('utf-8', 'replace'))
            except ValueError:
                return e.code, {}

    def workerAlive(self, sid):
        """活 worker = 端口文件在 + /health 通。"""
        info = self.readPort(sid)
        if not info or not info.get('port'):
            return None
        try:
            status, _ = self.workerRequest(sid, 'GET', '/health', timeout=3)
        except Exception:
            return None
        return info if status == 200 else None

    # ---- 生死 ----

    def spawnWorker(self, sid, spec):
        """detached 起 worker：front 退出绝不能带走它（拆分生命线）。"""
        self._workersDir()
        with open(self._specPath(sid), 'w', encoding='utf-8') as f:
            json.dump(spec, f, ensure_ascii=False)
        entry = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             'agent_node.py')
        cmd = [sys.executable, entry,
               '--worker', '--sid', sid, '--spec', self._specPath(sid),
               '--kimi', self.kimi_bin, '--data', self.data_dir]
        kwargs = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL,
                  'stderr': subprocess.DEVNULL, 'close_fds': True}
        if os.name == 'nt':
            kwargs['creationflags'] = CREATE_NO_WINDOW | 0x00000200  # +NEW_PROCESS_GROUP
        else:
            kwargs['start_new_session'] = True
        return subprocess.Popen(cmd, **kwargs)

    def waitWorkerReady(self, sid, budget=CREATE_LOAD_TIMEOUT_SEC):
        """等 worker 就绪（含 kimi spawn/initialize/fork/session/load 全程）。

        返回 (ok, payload)；超时/失败由调用方杀 worker 并按旧语义报错。
        超时前尽量带出 worker 自报的阶段与已 fork 副本 id，供 front 记残留。
        """
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            info = self.readPort(sid)
            if info and info.get('port'):
                try:
                    status, data = self.workerRequest(sid, 'GET', '/ready', timeout=5)
                    if status == 200 and data.get('ready'):
                        return True, data
                    if status == 200 and data.get('failed'):
                        return False, data
                except Exception:
                    pass
            time.sleep(0.2)
        data = {}
        if self.readPort(sid):
            try:
                status, payload = self.workerRequest(sid, 'GET', '/ready', timeout=2)
                if status == 200 and isinstance(payload, dict):
                    if payload.get('failed'):
                        return False, payload
                    data = dict(payload)
            except Exception:
                pass
        data['kind'] = 'wait-timeout'
        data['error'] = 'worker 就绪超时（%ds）' % budget
        return False, data

    @staticmethod
    def _killByPid(pid):
        if not pid:
            return
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(pid), '/F', '/T'],
                               capture_output=True, timeout=10,
                               creationflags=CREATE_NO_WINDOW)
            else:
                # worker 是组头（spawnWorker 的 start_new_session）：杀组才能
                # 连同它拉起的 kimi 子进程一起收。只杀 worker 自己会留下孤儿
                # kimi 继续持会话锁——下一次 create 撞「会话加载超时：可能正被
                # 其他 Kimi 进程占用」，同一工作树叠出两个 worker
                # （2026-11-30 反馈 bb9c2eba）
                try:
                    os.killpg(int(pid), 9)
                except (ProcessLookupError, PermissionError):
                    os.kill(int(pid), 9)   # 组已空（组头先退）：退回单杀
        except Exception:
            pass

    def killWorker(self, sid):
        info = self.readPort(sid)
        self._killByPid((info or {}).get('pid'))
        for p in (self._specPath(sid), self._portPath(sid),
                  self._forkArtifactPath(sid)):
            try:
                os.remove(p)
            except OSError:
                pass

    def killByPid(self, pid):
        """front 崩在 create 中途留下的孤儿 worker：按 pid 杀（prune 用）。"""
        self._killByPid(pid)


def createFailureMessage(payload, fork_path=False, remnant=''):
    """把 worker 就绪失败载荷映射成对外报错（区分加载超时/占用/fork）。

    fork_path=True 表示本次已是 fork 接手路径：不得再提示「请改用 fork 接手」。
    remnant 为已 fork 但未能清理的副本 id（kimi CLI 无删除命令，已登记复用）。
    """
    err = str((payload or {}).get('error') or '')
    kind = str((payload or {}).get('kind') or '')
    note = ''
    if remnant:
        note = ('；本次 fork 副本 %s 未能清理（kimi CLI 无删除命令），'
                '已登记供下次接手复用' % remnant)
    if kind == 'fork':
        return err or 'fork 失败'
    if kind == 'in-use' or 'in use' in err.lower():
        if fork_path:
            return '会话被占用（in use）：%s%s' % (err, note)
        return ('会话被占用（in use）：%s——可改用 fork 接手或先关闭占用进程%s'
                % (err, note))
    if kind == 'load-timeout' or (
            'session/load' in err and ('超时' in err or 'timeout' in err.lower())):
        if fork_path:
            return ('会话加载超时（90s）：已 fork 的副本加载未在时限内返回，'
                    '可能会话过大或 ACP 未响应%s' % note)
        return ('会话加载超时（90s）：session/load 未在时限内返回，可能正被'
                '其他 Kimi 进程占用或会话过大——可改用 fork 接手或稍后重试%s'
                % note)
    if kind == 'wait-timeout' or '就绪超时' in err:
        if fork_path:
            return ('worker 就绪超时（%ds）：fork/加载未在时限内完成%s'
                    % (CREATE_LOAD_TIMEOUT_SEC, note))
        return ('worker 就绪超时（%ds）：kimi ACP 启动未完成%s'
                % (CREATE_LOAD_TIMEOUT_SEC, note))
    return 'ACP 启动失败: %s' % (err or '未知错误')


def resolveAdoption(pool, resume_session_id, kimi_session_id, fork):
    """解析节点创建入参的 fork 语义：sessionId 只 load；fork 仅首次接手。

    返回 (adopt_kid, adopt_fork, fork_source, reused_fork)。
    """
    adopt_kid = str(resume_session_id or kimi_session_id or '')
    adopt_fork = bool(fork) and bool(kimi_session_id)         and not resume_session_id
    fork_source = str(kimi_session_id or '') if adopt_fork else ''
    reused_fork = pool.reuseResidualFork(fork_source) if adopt_fork else ''
    if reused_fork:
        adopt_kid, adopt_fork = reused_fork, False
    return adopt_kid, adopt_fork, fork_source, reused_fork


def handleCreateFailure(pool, sid, payload, fork_source='', reused_fork=''):
    """worker 创建失败：杀 worker、登记本次新 fork 副本，返回残留 id。"""
    art = pool.readForkArtifact(sid) or {}
    new_forked = str((payload or {}).get('forkedSessionId')
                     or art.get('forkedSessionId') or '')
    pool.killWorker(sid)
    if not fork_source:
        return ''
    forked = new_forked or reused_fork
    if forked:
        pool.recordFailedFork(fork_source, forked)
    return forked
