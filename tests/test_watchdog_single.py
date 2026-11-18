# -*- coding: utf-8 -*-
"""watchdog 单实例锁 — 锁必须落在同一字节上，否则会拉起整套重复服务。

2026-11-18 实测：XMU 上出现两个 watchdog → 各自把 app/sessiond/agent_node
又拉了一份。原因是用 'a+' 打开锁文件后位置在末尾，两个进程锁的是不同字节。
"""
import config
from modules import state as stateModule  # noqa: F401  确认依赖可用
import watchdog


def test_lock_is_taken_at_offset_zero(tmp_path, monkeypatch):
    """锁文件里有内容时（'a+' 的位置在末尾）也必须锁第 0 字节——
    这是两实例并存的根因：各锁各的字节，谁也没挡住谁。"""
    path = tmp_path / 'watchdog.lock'
    path.write_text('x' * 40, encoding='utf-8')
    monkeypatch.setattr(config, 'statePath', lambda name: str(path))
    monkeypatch.setattr(watchdog, '_lockHandle', None)
    watchdog._singleInstance()
    assert watchdog._lockHandle.tell() == 0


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
