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
CREATE_LOAD_TIMEOUT_SEC = 60   # 等 worker 就绪的上限（含 kimi spawn/load）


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
        """等 worker 就绪（含 kimi spawn/initialize/session/load 全程）。

        返回 (ok, payload)；超时/失败由调用方杀 worker 并按旧语义报错。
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
        return False, {'error': 'worker 就绪超时'}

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
        for p in (self._specPath(sid), self._portPath(sid)):
            try:
                os.remove(p)
            except OSError:
                pass

    def killByPid(self, pid):
        """front 崩在 create 中途留下的孤儿 worker：按 pid 杀（prune 用）。"""
        self._killByPid(pid)
