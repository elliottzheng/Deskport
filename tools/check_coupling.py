# -*- coding: utf-8 -*-
"""耦合与纪律门禁（批次 structure-gates 首片：A1 / C1 / C5）。

设计稿 docs/plan/structure-gates.md。本文件实现其中三条零误报规则：

  A1  import 环：modules/ agent_node/ tools/ 与根目录 .py 的**模块级**
      import 图不允许环。函数体内的惰性 import 不算边——那是打破环的
      正当手段，不是违规。
  C1  锁纪律：持 self.<非重入锁>（threading.Lock 形态）时，不得调用
      同一把锁的方法，也不得嵌套再拿同一把锁。规则化 node_front
      create/markDead 持锁调 _save 的生产热路径死锁。
  C5  桩-门面一致性：测试文件用了 dir() 公开面差集约定（两个 dir()
      集合推导）时，必须同时存在 superset 判定（`a - b` / `a <= b` /
      issubset）——桩追不上门面时这里红，接口漂移的机械防线。

用法: python tools/check_coupling.py；退出码: 有 error → 1，否则 0。
check_structure.py 通过 scan(root) 并入同一条门禁链。
"""
import argparse
import ast
import os
import re
import sys
import warnings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_DIRS = ('modules', 'agent_node', 'tools')
FIX_HINT = '（规则与修法见 docs/plan/structure-gates.md）'


def read_tree(path):
    with open(path, encoding='utf-8', errors='replace') as f:
        text = f.read()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', SyntaxWarning)
            return ast.parse(text)
    except SyntaxError:
        return None


def _pkg_py_files(root, pkg):
    """包内全部 .py（递归子包）: [(点分模块名, 相对路径, 绝对路径)]。

    子包拆分（modules/federation/ 等）后门禁不得丢覆盖：__init__.py
    归到包名本身，其余按相对路径拼点分名。"""
    base = os.path.join(root, pkg)
    out = []
    if not os.path.isdir(base):
        return out
    for dirpath, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d != '__pycache__']
        for name in sorted(files):
            if not name.endswith('.py'):
                continue
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root).replace('\\', '/')
            dotted = rel[:-3].replace('/', '.')
            if dotted.endswith('.__init__'):
                dotted = dotted[:-len('.__init__')]
            out.append((dotted, rel, path))
    return out


def _py_files(root):
    """内部节点表: {模块名: 路径}。根目录 .py 用裸名，包内用 pkg.mod
    （含子包 pkg.sub.mod）。"""
    nodes = {}
    for name in sorted(os.listdir(root)):
        if name.endswith('.py'):
            nodes[name[:-3]] = os.path.join(root, name)
    for pkg in PKG_DIRS:
        for dotted, _rel, path in _pkg_py_files(root, pkg):
            nodes[dotted] = path
    return nodes


# ---------- A1: import 环 ----------

def _resolve_from(node, pkg):
    """ImportFrom → 候选目标模块名集合（不含父包——父包先于子模块初始化，
    把父包当边会造出运行时不存在的假环）。"""
    out = set()
    if node.level:
        parts = pkg.split('.') if pkg else []
        if not parts:
            return out
        base = parts[:len(parts) - (node.level - 1)] if node.level > 1 else parts
        stem = '.'.join(base + ([node.module] if node.module else []))
        if node.module:
            out.add(stem)
        else:
            for a in node.names:            # from . import x
                out.add('.'.join(base + [a.name]))
        return out
    if node.module:
        out.add(node.module)
        for a in node.names:                # from a.b import x → a.b.x
            out.add('%s.%s' % (node.module, a.name))
    return out


def _top_level_imports(tree, pkg):
    """模块级 import 目标（含 try/if 包裹的条件 import；不含函数体内惰性 import）。"""
    out = set()

    def visit(body):
        for node in body:
            if isinstance(node, ast.Import):
                for a in node.names:
                    out.add(a.name)
            elif isinstance(node, ast.ImportFrom):
                out.update(_resolve_from(node, pkg))
            elif isinstance(node, ast.Try):
                visit(node.body)
                for h in node.handlers:
                    visit(h.body)
                visit(node.orelse)
                visit(node.finalbody)
            elif isinstance(node, ast.If):
                visit(node.body)
                visit(node.orelse)

    visit(tree.body)
    return out


def scan_cycles(root, errors):
    nodes = _py_files(root)
    edges = {}
    for name, path in nodes.items():
        tree = read_tree(path)
        if tree is None:
            continue
        pkg = name.rsplit('.', 1)[0] if '.' in name else ''
        targets = _top_level_imports(tree, pkg)
        edges[name] = sorted(t for t in targets if t in nodes and t != name)

    reported = set()
    color = {n: 0 for n in nodes}           # 0 白 1 灰 2 黑
    path = []

    def dfs(u):
        color[u] = 1
        path.append(u)
        for v in edges.get(u, ()):
            if color.get(v) == 1:           # 回边 → 环
                cycle = path[path.index(v):] + [v]
                key = frozenset(cycle)
                if key not in reported:
                    reported.add(key)
                    errors.append('import 环: %s（模块级 import；打破法：'
                                  '下沉共享层或改函数内惰性 import）%s'
                                  % (' → '.join(cycle), FIX_HINT))
            elif color.get(v) == 0:
                dfs(v)
        path.pop()
        color[u] = 2

    for n in sorted(nodes):
        if color[n] == 0:
            dfs(n)


# ---------- C1: 锁纪律 ----------

def _self_attr(node):
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
            and node.value.id == 'self':
        return node.attr
    return None


def _is_plain_lock(value):
    """self._x = threading.Lock() / Lock() 形态；RLock 可重入，不算。"""
    if not isinstance(value, ast.Call):
        return False
    f = value.func
    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', None)
    return name == 'Lock'


def _with_lock_attrs(with_node):
    return [a for a in (_self_attr(i.context_expr)
                        for i in with_node.items) if a]


def _scan_class_locks(cls, rel, errors):
    locks = set()
    for node in ast.walk(cls):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            attr = _self_attr(node.targets[0])
            if attr and _is_plain_lock(node.value):
                locks.add(attr)
    if not locks:
        return
    takes = {a: set() for a in locks}       # 锁属性 → 会拿它的方法名
    withs = []                              # (锁属性, With 节点, 所在方法名)
    for item in cls.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(item):
            if isinstance(sub, ast.With):
                for a in _with_lock_attrs(sub):
                    if a in locks:
                        takes[a].add(item.name)
                        withs.append((a, sub, item.name))
    for attr, with_node, method in withs:
        for sub in ast.walk(with_node):
            if sub is not with_node and isinstance(sub, ast.With) \
                    and attr in _with_lock_attrs(sub):
                errors.append('%s:%d %s() 持 self.%s 又嵌套再拿同一把非重入锁'
                              '（先释放再拿，或改用 RLock 并说明理由）%s'
                              % (rel, sub.lineno, method, attr, FIX_HINT))
            if isinstance(sub, ast.Call):
                name = _self_attr(sub.func)
                if name and name in takes[attr]:
                    errors.append('%s:%d %s() 持 self.%s 调 self.%s()'
                                  '（%s 会拿同一把非重入锁，生产热路径死锁；'
                                  '把调用移出锁外）%s'
                                  % (rel, sub.lineno, method, attr, name,
                                     name, FIX_HINT))


def scan_locks(root, errors):
    for pkg in PKG_DIRS:
        for _dotted, rel, path in _pkg_py_files(root, pkg):
            tree = read_tree(path)
            if tree is None:
                continue
            for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
                _scan_class_locks(cls, rel, errors)
    for name in sorted(os.listdir(root)):
        if not name.endswith('.py'):
            continue
        tree = read_tree(os.path.join(root, name))
        if tree is None:
            continue
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            _scan_class_locks(cls, name, errors)


# ---------- C5: 桩-门面一致性 ----------

def _is_dir_comp(value):
    """{m for m in dir(X) ...} 形态的公开面集合推导。"""
    if not isinstance(value, ast.SetComp) or len(value.generators) != 1:
        return False
    it = value.generators[0].iter
    return isinstance(it, ast.Call) and isinstance(it.func, ast.Name) \
        and it.func.id == 'dir'


def scan_stub_parity(root, errors):
    tdir = os.path.join(root, 'tests')
    if not os.path.isdir(tdir):
        return
    for name in sorted(os.listdir(tdir)):
        if not name.endswith('.py'):
            continue
        rel = 'tests/%s' % name
        tree = read_tree(os.path.join(tdir, name))
        if tree is None:
            continue
        dirvars = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name) \
                    and _is_dir_comp(node.value):
                dirvars.add(node.targets[0].id)
        if len(dirvars) < 2:
            continue
        wrong = ''
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.Assert,
                                     ast.Expr)):
                continue
            seg = ast.unparse(node)
            hit = set(re.findall(r'\w+', seg)) & dirvars
            if len(hit) < 2 or not re.search(r'-|<=|>=|issubset|issuperset', seg):
                continue
            if {'real', 'stub'} <= dirvars:
                if re.search(r'\breal\s*-\s*stub\b|\breal\s*<=\s*stub\b'
                             r'|\breal\.issubset\(\s*stub'
                             r'|\bstub\s*>=\s*real\b'
                             r'|\bstub\.issuperset\(\s*real', seg):
                    break                     # 方向正确：门面 ⊆ 桩
                wrong = seg
            else:
                break                         # 非约定命名，有差集判定即过
        else:
            errors.append('%s 用了 dir() 公开面差集约定（%s）但缺 superset 判定'
                          '——补 `missing = real - stub; assert not missing`'
                          '（桩必须覆盖门面全部公开方法）%s%s'
                          % (rel, '/'.join(sorted(dirvars)),
                             ('；现有判定方向反了: %s' % wrong) if wrong else '',
                             FIX_HINT))


def scan(root=None):
    """并入 check_structure 门禁链的入口: 返回 (errors, warnings)。"""
    root = root or ROOT
    errors = []
    scan_cycles(root, errors)
    scan_locks(root, errors)
    scan_stub_parity(root, errors)
    return errors, []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=ROOT, help='仓库根目录（测试用）')
    args = parser.parse_args()
    errors, warnings = scan(args.root)
    for w in warnings:
        print('[warn] ' + w)
    for e in errors:
        print('[fail] ' + e)
    print('coupling: %d errors, %d warnings' % (len(errors), len(warnings)))
    return 1 if errors else 0


if __name__ == '__main__':
    sys.exit(main())
