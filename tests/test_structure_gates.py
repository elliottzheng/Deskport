# -*- coding: utf-8 -*-
"""门禁自检（structure-gates 首片 A1/C1/C5）：每条规则一个故意违反的
最小 fixture，断言工具报出对应规则——门禁自己坏掉时这些测试红。

设计稿 docs/plan/structure-gates.md §3.3：「门禁也要被门禁」。
"""
import os
import sys

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'tools')
sys.path.insert(0, TOOLS)

import check_coupling  # noqa: E402


def _write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def _mini_repo(root):
    """空壳仓库：只有门禁要扫的目录，避免扫到真实代码。"""
    for d in ('modules', 'agent_node', 'tools', 'tests'):
        os.makedirs(os.path.join(root, d), exist_ok=True)


# ---------- A1: import 环 ----------

def test_a1_reports_module_level_cycle(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'modules/a.py', 'from modules.b import x\n')
    _write(tmp_path, 'modules/b.py', 'from modules.a import y\n')
    errors, _ = check_coupling.scan(str(tmp_path))
    assert any('import 环' in e and 'modules.a' in e and 'modules.b' in e
               for e in errors), errors


def test_a1_clean_when_acyclic(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'modules/a.py', 'from modules.b import x\n')
    _write(tmp_path, 'modules/b.py', 'x = 1\n')
    errors, _ = check_coupling.scan(str(tmp_path))
    assert not errors, errors


def test_a1_lazy_import_breaks_cycle(tmp_path):
    """函数内惰性 import 是打破环的正当手段，不算边。"""
    _mini_repo(tmp_path)
    _write(tmp_path, 'modules/a.py', 'from modules.b import x\n')
    _write(tmp_path, 'modules/b.py',
           'def f():\n    from modules.a import y\n    return y\n')
    errors, _ = check_coupling.scan(str(tmp_path))
    assert not errors, errors


def test_a1_reports_relative_cycle(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'modules/a.py', 'from .b import x\n')
    _write(tmp_path, 'modules/b.py', 'from .a import y\n')
    errors, _ = check_coupling.scan(str(tmp_path))
    assert any('import 环' in e for e in errors), errors


# ---------- C1: 锁纪律 ----------

_DEADLOCK = '''
import threading


class Reg:
    def __init__(self):
        self._lock = threading.Lock()

    def _save(self):
        with self._lock:
            pass

    def create(self):
        with self._lock:
            self._save()
'''


def test_c1_reports_hold_lock_call_save(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'agent_node/node_front.py', _DEADLOCK)
    errors, _ = check_coupling.scan(str(tmp_path))
    assert any('持 self._lock 调 self._save()' in e for e in errors), errors


def test_c1_clean_when_call_outside_lock(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'agent_node/node_front.py', _DEADLOCK.replace(
        '        with self._lock:\n            self._save()\n',
        '        self._save()\n'))
    errors, _ = check_coupling.scan(str(tmp_path))
    assert not errors, errors


def test_c1_reports_nested_reacquire(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'modules/store.py', '''
import threading


class S:
    def __init__(self):
        self._lock = threading.Lock()

    def m(self):
        with self._lock:
            with self._lock:
                pass
''')
    errors, _ = check_coupling.scan(str(tmp_path))
    assert any('嵌套再拿同一把非重入锁' in e for e in errors), errors


def test_c1_rlock_is_exempt(tmp_path):
    """RLock 可重入，持锁再拿不判违规。"""
    _mini_repo(tmp_path)
    _write(tmp_path, 'modules/store.py', '''
import threading


class S:
    def __init__(self):
        self._lock = threading.RLock()

    def _save(self):
        with self._lock:
            pass

    def m(self):
        with self._lock:
            self._save()
''')
    errors, _ = check_coupling.scan(str(tmp_path))
    assert not errors, errors


def test_c1_sequential_withs_are_fine(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'modules/store.py', '''
import threading


class S:
    def __init__(self):
        self._lock = threading.Lock()

    def _save(self):
        with self._lock:
            pass

    def m(self):
        with self._lock:
            pass
        self._save()
''')
    errors, _ = check_coupling.scan(str(tmp_path))
    assert not errors, errors


# ---------- C5: 桩-门面一致性 ----------

_PARITY_OK = '''
import node_front


class _Stub:
    def a(self):
        pass

    def b(self):
        pass


def test_stub_covers_facade():
    real = {m for m in dir(node_front.Reg) if not m.startswith('_')}
    stub = {m for m in dir(_Stub) if not m.startswith('_')}
    missing = real - stub
    assert not missing, '桩缺少门面方法: %s' % sorted(missing)
'''

_PARITY_MISSING = '''
import node_front


class _Stub:
    def a(self):
        pass


def test_stub_covers_facade():
    real = {m for m in dir(node_front.Reg) if not m.startswith('_')}
    stub = {m for m in dir(_Stub) if not m.startswith('_')}
    assert real and stub
'''


def test_c5_clean_with_superset_assertion(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'tests/test_stub.py', _PARITY_OK)
    errors, _ = check_coupling.scan(str(tmp_path))
    assert not errors, errors


def test_c5_reports_missing_superset(tmp_path):
    _mini_repo(tmp_path)
    _write(tmp_path, 'tests/test_stub.py', _PARITY_MISSING)
    errors, _ = check_coupling.scan(str(tmp_path))
    assert any('缺 superset 判定' in e and 'tests/test_stub.py' in e
               for e in errors), errors


def test_c5_reports_wrong_direction_only(tmp_path):
    """只断言 stub - real（反向）同样不过——差集方向必须是门面 ⊂ 桩。"""
    _mini_repo(tmp_path)
    _write(tmp_path, 'tests/test_stub.py', _PARITY_OK.replace(
        'missing = real - stub', 'missing = stub - real'))
    errors, _ = check_coupling.scan(str(tmp_path))
    assert any('缺 superset 判定' in e for e in errors), errors
