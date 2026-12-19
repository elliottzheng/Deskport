# -*- coding: utf-8 -*-
"""模型可用性探测（R4-10）：对每个模型做一次最小调用，结果缓存 24h。

为什么用 `kimi -p` 而不是 ACP 会话：判定信号干净——退出码 0 = 可用，
别名不存在/后端故障 = 非零退出 + stderr，后端挂死 = 超时杀掉；而 ACP 里
"模型坏了"可能只是 turn 内一条错误 update，语义含混。且 -p 进程自然退出，
无需托管 JSON-RPC。代价：每次探测留一条 kimi 会话记录（kimi 没有
session 删除接口），量级 = 探测次数，靠"默认只测 defaultModel + 近 7 天
用过的"控制（全量留给手动触发）。

并发 ≤2 的后台 worker；缓存落盘 model_status.json，node 重启不丢。可用与
明确失败缓存 24h；超时只缓存 60s，避免一次慢调用把模型钉死一天。/health
只读内存缓存，绝不为探测阻塞。纯标准库，与 agent_node 其余部分同约束。
"""
import json
import os
import subprocess
import threading
import time
from collections import deque

PROBE_PROMPT = 'ok'
PROBE_TIMEOUT_SEC = 30
PROBE_TIMEOUT_MIN_SEC = 5
PROBE_TIMEOUT_MAX_SEC = 600
CACHE_TTL_SEC = 24 * 3600
TIMEOUT_CACHE_TTL_SEC = 60
MAX_WORKERS = 2
MAX_QUEUE_MODELS = 200
CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


def nowMs():
    return int(time.time() * 1000)


def probeReason(error):
    """探测错误原因：timeout 与明确不可用分开，旧缓存也按文案兼容。"""
    return 'timeout' if str(error or '').startswith('探测超时') else 'unavailable'


def probeOnce(kimi_bin, model, cwd, timeout=PROBE_TIMEOUT_SEC):
    """一次最小调用：kimi -p ok --model <别名>。返回 (usable, error)。"""
    if not kimi_bin:
        return False, 'kimi 不可执行'
    cmd = [kimi_bin, '-p', PROBE_PROMPT, '--model', model]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=timeout,
                              cwd=cwd, creationflags=CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, '探测超时(%ds)' % int(timeout)
    except OSError as e:
        return False, 'kimi 启动失败: %s' % e
    if proc.returncode == 0:
        return True, ''
    out = '\n'.join(x for x in ((proc.stderr or '').strip(),
                                (proc.stdout or '').strip()) if x)
    return False, (out[:300] or ('退出码 %s' % proc.returncode))


class ModelProber:
    """模型可用性缓存 + ≤2 并发后台探测。

    缓存条目 {usable, checkedAt, error, reason, timeoutSec?}；可用与明确
    失败按 24h TTL，超时按 60s TTL，过期条目 usable 报 None（可放行可复测）。
    """

    def __init__(self, kimi_bin, data_dir, probe_fn=None):
        self.kimi_bin = kimi_bin
        self.data_dir = data_dir
        self.probe_fn = probe_fn or probeOnce
        self.probe_cwd = os.path.join(data_dir, 'probe-cwd')
        self._path = os.path.join(data_dir, 'model_status.json')
        self._cond = threading.Condition()
        self._status = {}       # model -> 原始条目（未判过期）
        self._queued = set()    # 已排队/在测，防止重复调用
        self._queue = deque()
        self._load()
        os.makedirs(self.probe_cwd, exist_ok=True)
        for _ in range(MAX_WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()

    # ---- 存取 ----
    def _load(self):
        try:
            with open(self._path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        for model, item in (data or {}).items():
            if isinstance(item, dict) and isinstance(item.get('usable'), bool):
                error = str(item.get('error') or '')[:300]
                reason = item.get('reason') or ('ok' if item['usable'] else probeReason(error))
                if reason not in ('timeout', 'unavailable', 'ok'):
                    reason = probeReason(error)
                entry = {'usable': item['usable'],
                         'checkedAt': int(item.get('checkedAt') or 0),
                         'error': error, 'reason': reason}
                if reason == 'timeout':
                    try:
                        entry['timeoutSec'] = int(item.get('timeoutSec') or 0)
                    except (TypeError, ValueError):
                        pass
                self._status[str(model)] = entry

    def _save(self):
        with self._cond:
            snapshot = {k: dict(v) for k, v in self._status.items()}
        tmp = self._path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self._path)
        except OSError:
            pass

    # ---- 查询 ----
    def _effective(self, model):
        item = self._status.get(model)
        if item is None:
            return {'usable': None, 'checkedAt': 0, 'error': ''}
        ttl = TIMEOUT_CACHE_TTL_SEC if item.get('reason') == 'timeout' else CACHE_TTL_SEC
        age = nowMs() - item['checkedAt']
        if age > ttl * 1000:
            return {'usable': None, 'checkedAt': item['checkedAt'], 'error': ''}
        out = dict(item)
        if item.get('reason') == 'timeout':
            out['retryAfterSec'] = max(0, int(ttl - age / 1000))
        return out

    def status(self, declared=()):
        """{model: {usable: true|false|null, checkedAt, error, reason, ...}}。

        declared 里的未探测模型也带 usable=null 条目——调用方据此区分
        「还没探测」与「探测过可用」。
        """
        models = set(self._status) | {str(m or '').strip() for m in declared}
        with self._cond:
            return {m: self._effective(m) for m in sorted(m for m in models if m)}

    def usableModels(self, declared=()):
        return [m for m, item in self.status(declared).items()
                if item['usable'] is True]

    def isUsable(self, model):
        """true / false / None（没探测或已过期）。"""
        return self._effective(str(model or '').strip())['usable']

    # ---- 触发 ----
    def probe(self, models, force=True, timeout=PROBE_TIMEOUT_SEC):
        """把模型排进后台队列，返回本次排队的模型名列表。

        force=False 用于默认扫描：24h 内测过的直接跳过，超时只跳过 60s。
        已在队列/在测的模型不去重判断 force，一律跳过（避免并发双份调用）。
        timeout 透传给每次最小调用，限制在 5–600 秒，缺省 30 秒。
        """
        try:
            timeout = max(PROBE_TIMEOUT_MIN_SEC,
                          min(int(timeout or PROBE_TIMEOUT_SEC), PROBE_TIMEOUT_MAX_SEC))
        except (TypeError, ValueError):
            timeout = PROBE_TIMEOUT_SEC
        now = nowMs()
        queued = []
        with self._cond:
            for raw in models or []:
                model = str(raw or '').strip()
                if not model or len(model) > 200 or model in self._queued:
                    continue
                if not force:
                    item = self._status.get(model)
                    ttl = (TIMEOUT_CACHE_TTL_SEC if item
                           and item.get('reason') == 'timeout' else CACHE_TTL_SEC)
                    if item and now - item['checkedAt'] <= ttl * 1000:
                        continue
                self._queued.add(model)
                self._queue.append((model, timeout))
                queued.append(model)
            if queued:
                self._cond.notify_all()
        return queued

    def pending(self):
        with self._cond:
            return len(self._queued)

    # ---- worker ----
    def _worker(self):
        while True:
            with self._cond:
                while not self._queue:
                    self._cond.wait()
                model, timeout = self._queue.popleft()
            started = time.monotonic()
            try:
                usable, error = self.probe_fn(self.kimi_bin, model,
                                              self.probe_cwd, timeout=timeout)
            except Exception as e:   # 探测函数本身不许弄死 worker
                usable, error = False, '探测异常: %s' % e
            took = time.monotonic() - started
            reason = 'ok' if usable else probeReason(error)
            entry = {'usable': bool(usable), 'checkedAt': nowMs(),
                     'error': str(error or '')[:300], 'reason': reason}
            if reason == 'timeout':
                entry['timeoutSec'] = timeout
            with self._cond:
                self._status[model] = entry
                self._queued.discard(model)
                self._save()
            print('[model-probe] %s -> %s (%.1fs)%s'
                  % (model, 'usable' if usable else 'unusable', took,
                     (' ' + str(error)[:120]) if error else ''), flush=True)
