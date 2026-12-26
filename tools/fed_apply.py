# -*- coding: utf-8 -*-
"""联邦更新落盘器 — 由成员的 web 进程以「脱离」方式拉起，独立完成
备份 → 覆盖 → 重启 → 健康检查 → 失败回滚。

为什么必须脱离: 它要杀掉正在跑旧代码的 web 进程；跑在请求线程里会把自己
一起带走，UPDATE 也就没人收尾。

只用标准库 + psutil（成员装了 Deskport 就有）; 不 import 本仓任何模块 ——
覆盖过程中 modules/ 正在被替换, 早导入会拿到半新半旧的代码。

用法（成员端 fed_update 自动拼）:
    python tools/fed_apply.py --zip <bundle.zip> --build <stamp>
        --root <install dir> --state-dir <state> --health-url <url>
        [--kill-pid <web pid>] [--dry-run] [--no-restart]
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile

MB = 1024 * 1024
STAGING_KEEP = 2
# 永远不覆盖的本地文件: 配置与运行期状态属于这台机器
PROTECTED = {'config.json', '.agent-token', '.deploy-version',
            '.deploy-version.local'}
HEALTH_TIMEOUT = 150          # 秒: watchdog 30s 轮询 + 启动时间
PORT_RELEASE_TIMEOUT = 40


def now():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def log(status, **fields):
    print(('[fed-apply] ' + json.dumps(fields, ensure_ascii=False)))
    try:
        os.makedirs(os.path.dirname(status), exist_ok=True)
        state = {'updatedAt': now()}
        if os.path.isfile(status):
            try:
                with io.open(status, encoding='utf-8') as f:
                    state = json.load(f)
            except (OSError, ValueError):
                pass
        state.update(fields)
        state['updatedAt'] = now()
        tmp = status + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(state, ensure_ascii=False, indent=1))
        os.replace(tmp, status)
    except OSError:
        pass


def sha256File(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 * MB), b''):
            h.update(chunk)
    return h.hexdigest()


def readManifest(zpath):
    with zipfile.ZipFile(zpath) as z:
        raw = z.read('_manifest.json')
    return json.loads(raw.decode('utf-8'))


def deployMetadata(manifest, build):
    dirty = manifest.get('dirty') or False
    return {'build': str(build or ''),
            'commit': str(manifest.get('commit') or '').strip(),
            'dirty': dirty is True or str(dirty).strip().lower() == 'true'}


def writeDeployVersion(root, metadata):
    path = os.path.join(root, '.deploy-version')
    with io.open(path, 'w', encoding='utf-8') as f:
        f.write(json.dumps(metadata, ensure_ascii=False, separators=(',', ':')))
    return path


def safeRel(rel):
    """zip-slip 防护 (Gemini P1-2): 包内/清单相对路径归一化校验。
    拒绝绝对路径、盘符、.. 段、空段与 NUL; 反斜杠按分隔符处理
    (Windows 上 ..\\evil 同样是穿越)。返回归一化正斜杠相对路径。"""
    rel = str(rel or '').replace('\\', '/')
    if not rel or '\x00' in rel or rel.startswith('/') or ':' in rel.split('/')[0]:
        raise ValueError('非法包内路径: %r' % rel)
    parts = [p for p in rel.split('/') if p not in ('', '.')]
    if not parts or '..' in parts:
        raise ValueError('非法包内路径: %r' % rel)
    return '/'.join(parts)


def safeJoin(base, rel):
    """rel 落在 base 之下才返回目标路径, 否则 ValueError。
    realpath 解析父目录符号链接, 防 staging/root 内链接指外。"""
    rel = safeRel(rel)
    base = os.path.realpath(base)
    dst = os.path.realpath(os.path.join(base, *rel.split('/')))
    if os.path.commonpath([base, dst]) != base:
        raise ValueError('包内路径越界: %r' % rel)
    return dst


def entriesOf(zpath):
    """返回 [(zip 内名, 目标相对路径)]；GitHub zipball 那种单一顶层目录会剥掉。"""
    with zipfile.ZipFile(zpath) as z:
        names = [n for n in z.namelist() if not n.endswith('/')]
    roots = {n.split('/', 1)[0] for n in names}
    strip = ''
    if len(roots) == 1 and '(' not in list(roots)[0]:
        only = roots.pop()
        prefixed = [n for n in names if n.startswith(only + '/')]
        if len(prefixed) == len(names) and '_manifest.json' not in names:
            strip = only + '/'
    out = []
    for n in names:
        k = n[len(strip):] if strip and n.startswith(strip) else n
        if not k or k == '_manifest.json':
            continue
        out.append((n, safeRel(k)))   # zip-slip: 入口即拒穿越条目
    return out


def backupFiles(root, rels, backupDir):
    os.makedirs(backupDir, exist_ok=True)
    saved = []
    for rel in rels:
        src = safeJoin(root, rel)
        if not os.path.isfile(src):
            continue
        dst = safeJoin(backupDir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        saved.append(rel)
    with io.open(os.path.join(backupDir, '_backup.json'), 'w', encoding='utf-8') as f:
        f.write(json.dumps(saved, ensure_ascii=False))
    return saved


def restoreFiles(root, backupDir):
    meta = os.path.join(backupDir, '_backup.json')
    if not os.path.isfile(meta):
        return 0
    with io.open(meta, encoding='utf-8') as f:
        saved = json.load(f)
    for rel in saved:
        try:
            src = safeJoin(backupDir, rel)
            dst = safeJoin(root, rel)
        except ValueError:
            continue    # 备份清单被篡改的越界条目跳过, 不写穿 root
        if os.path.isfile(src):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
    return len(saved)


def applyBundle(zpath, root, staging):
    """解到 staging 再逐个覆盖: 半路失败不会留半新半旧的 modules/。"""
    if os.path.isdir(staging):
        shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, exist_ok=True)
    written = []
    with zipfile.ZipFile(zpath) as z:
        for src, rel in entriesOf(zpath):
            base = os.path.basename(rel)
            if base in PROTECTED:
                continue
            dst = safeJoin(staging, rel)   # 必须落在 staging 之下
            os.makedirs(os.path.dirname(dst) or staging, exist_ok=True)
            with z.open(src) as fin, open(dst, 'wb') as fout:
                shutil.copyfileobj(fin, fout)
            written.append(rel)
    for rel in written:
        src = safeJoin(staging, rel)
        dst = safeJoin(root, rel)   # 必须落在 root 之下
        os.makedirs(os.path.dirname(dst) or root, exist_ok=True)
        tmp = dst + '.fed-new'
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    return written


def portGone(healthUrl):
    """健康端点连不上 = 旧进程确实走了。"""
    import urllib.error
    import urllib.request
    for _ in range(PORT_RELEASE_TIMEOUT * 2):
        try:
            with urllib.request.urlopen(healthUrl, timeout=1) as r:
                r.read(1)
        except urllib.error.HTTPError:
            return True          # 端口在、回错也算活着的是别人; 保守返回 True
        except Exception:
            return True
        time.sleep(0.5)
    return False


def healthy(healthUrl, deadline):
    import urllib.request
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(healthUrl, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def killPid(pid):
    try:
        import psutil
        p = psutil.Process(pid)
        p.terminate()
        try:
            p.wait(timeout=15)
        except psutil.TimeoutExpired:
            p.kill()
        return True
    except Exception:
        return False


def watchdogAlive(root):
    """只看**这个安装目录**的 watchdog：本机还跑着别的实例时，把它们的看门狗
    当成本机的会等到天荒地老（它拉的是别的目录、别的端口）。"""
    root = os.path.normcase(os.path.abspath(root))
    try:
        import psutil
        for p in psutil.process_iter(['cmdline', 'cwd']):
            cmd = ' '.join(p.info.get('cmdline') or [])
            if 'watchdog.py' not in cmd:
                continue
            cwd = p.info.get('cwd') or ''
            if cwd and os.path.normcase(os.path.abspath(cwd)) == root:
                return True
    except Exception:
        pass
    return False


def launch(root):
    vbs = os.path.join(root, 'start-hidden.vbs')
    if not os.path.isfile(vbs):
        return False
    try:
        subprocess.Popen(['wscript.exe', vbs], cwd=root,
                         creationflags=0x00000008 | 0x00000200)   # DETACHED | NEW_GROUP
        return True
    except OSError:
        return False


def restart(args, root):
    if args.kill_pid:
        killPid(args.kill_pid)
        portGone(args.health_url)
    if watchdogAlive(root):
        # watchdog 自己会在 30s 内拉起 web; 这里只等
        return 'watchdog'
    if launch(root):
        return 'vbs'
    return ''


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--zip', required=True)
    ap.add_argument('--build', required=True)
    ap.add_argument('--root', required=True)
    ap.add_argument('--state-dir', required=True)
    ap.add_argument('--health-url', default='')
    ap.add_argument('--kill-pid', type=int, default=0)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--no-restart', action='store_true')
    args = ap.parse_args(argv)

    root = os.path.abspath(args.root)
    updDir = os.path.join(args.state_dir, 'fed-update')
    os.makedirs(updDir, exist_ok=True)
    status = os.path.join(updDir, 'status.json')
    staging = os.path.join(updDir, 'staging-' + args.build)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backupDir = os.path.join(updDir, 'backup-' + stamp)

    log(status, state='running', build=args.build, step='verify')
    try:
        manifest = readManifest(args.zip)
    except (OSError, ValueError, KeyError) as exc:
        log(status, state='failed', build=args.build, step='verify',
            message='包损坏或缺少 _manifest.json: %s' % exc)
        return 2
    if manifest.get('build') != args.build:
        log(status, state='failed', build=args.build, step='verify',
            message='包内构建号 %s 与请求 %s 不一致' % (manifest.get('build'), args.build))
        return 2

    try:
        rels = sorted(safeRel(r) for r in (manifest.get('files') or {}))
    except ValueError as exc:
        log(status, state='failed', build=args.build, step='verify',
            message='包内路径非法 (zip-slip 防护): %s' % exc)
        return 2
    metadata = deployMetadata(manifest, args.build)
    log(status, state='running', build=args.build, commit=metadata['commit'],
        dirty=metadata['dirty'], step='backup', files=len(rels))
    if args.dry_run:
        log(status, state='dry-run', build=args.build, files=len(rels))
        return 0
    saved = backupFiles(root, rels, backupDir)

    log(status, state='running', build=args.build, step='apply', backup=len(saved))
    try:
        written = applyBundle(args.zip, root, staging)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        restoreFiles(root, backupDir)
        log(status, state='failed', build=args.build, step='apply',
            message='覆盖失败，已还原: %s' % exc, backup=len(saved))
        return 3
    writeDeployVersion(root, metadata)
    log(status, state='running', build=args.build, commit=metadata['commit'],
        dirty=metadata['dirty'], step='applied', files=len(written))

    if args.no_restart or not args.health_url:
        log(status, state='applied', build=args.build,
            message='已落盘，未重启（--no-restart）', files=len(written))
        return 0

    log(status, state='running', build=args.build, step='restart')
    how = restart(args, root)
    if not how:
        log(status, state='applied', build=args.build, step='restart',
            message='已落盘但找不到重启方式（无 watchdog、无 start-hidden.vbs），请手动重启',
            files=len(written))
        return 0
    ok = healthy(args.health_url, time.time() + HEALTH_TIMEOUT)
    if ok:
        log(status, state='done', build=args.build, restart=how,
            files=len(written), health='ok', ok=True)
        return 0

    log(status, state='rolled-back', build=args.build, step='rollback',
        message='新进程未在 %ds 内恢复健康，回滚到上一版' % HEALTH_TIMEOUT)
    restoreFiles(root, backupDir)
    try:
        os.remove(os.path.join(root, '.deploy-version'))
    except OSError:
        pass
    restart(args, root)
    healthy(args.health_url, time.time() + HEALTH_TIMEOUT)
    log(status, state='rolled-back', build=args.build, step='rollback',
        message='已回滚并重启，新版本未生效', backup=len(saved),
        health='rolled-back', ok=False)
    return 4


if __name__ == '__main__':
    sys.exit(main())
