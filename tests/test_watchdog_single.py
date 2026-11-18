# -*- coding: utf-8 -*-
"""watchdog 单实例锁 — 锁必须落在同一字节上，否则会拉起整套重复服务。

2026-11-18 实测：XMU 上出现两个 watchdog → 各自把 app/sessiond/agent_node
又拉了一份。原因是用 'a+' 打开锁文件后位置在末尾，两个进程锁的是不同字节。
"""
import config
from modules import state as stateModule  # noqa: F401  确认依赖可用
import watchdog


def test_second_instance_exits(tmp_path, monkeypatch):
    path = tmp_path / 'watchdog.lock'
    monkeypatch.setattr(config, 'statePath', lambda name: str(path))
    monkeypatch.setattr(watchdog, '_lockHandle', None)
    watchdog._singleInstance()          # 第一个实例拿到锁
    try:
        watchdog._singleInstance()      # 第二个必须退出，而不是也拿到锁
        raise AssertionError('第二个实例没有退出，单实例锁失效')
    except SystemExit:
        pass


def test_concurrent_starts_survive_exactly_one(tmp_path):
    """两个真子进程同时抢启动：必须恰好活一个（XMU 双 watchdog 的回归）。

    旧的文件锁在并发启动时被绕过，XMU 上长出两套 watchdog + 全套服务。
    互斥体随进程死亡自动释放，看门狗死了也能被计划任务重新拉起。
    """
    import os
    import subprocess
    import sys
    import time
    env = os.environ.copy()
    env['APPDATA'] = str(tmp_path)
    procs = [subprocess.Popen(
        [sys.executable, '-c',
         'import sys; sys.argv=["watchdog.py"];'
         'import config, watchdog; watchdog._singleInstance();'
         'import os, time; print(os.getpid(), flush=True); time.sleep(4)'],
        env=env, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    try:
        outs = [p.communicate(timeout=15)[0].strip() for p in procs]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
    survivors = [o for o in outs if o]
    assert len(survivors) == 1, outs
