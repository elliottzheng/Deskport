# -*- coding: utf-8 -*-
"""更新摘要与缓应用（批次 UPDATE-NOTES）— 成员面的联邦更新实现。

为什么从 fed_update 拆出来：fed_update.py 撞 400 行预算（超预算文件只减
不增），成员面（收包/落盘器/状态文件）整体搬到这里，中枢面留在 fed_update。

更新摘要（主人 2026-11-19 拍板）：每次更新必须回答三件事——缺什么（title/
summary/changes）、多急（urgency：critical 打断忙时任务立即应用；normal/
optional 等空闲）、断什么（restart：web-only 终端会话不断）。摘要随包分发
（update-summary.json），部署门禁强制：没有摘要不许部署，不做静默缺省。

缓应用：成员有任务在跑时，非 critical 更新只存包 + 状态记 waiting-idle，
watchIdle 线程等空闲后自动交给落盘器；web 中途重启也不丢（register 时
resumeIfWaiting 接回）。critical 是唯一打断忙时任务的级别。
"""
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import threading
import time
import zipfile

import requests
from flask import Blueprint, jsonify, request

import config
import modules.meta as meta
from modules import events

_log = logging.getLogger('update-notes')
blueprint = Blueprint('update_notes', __name__)

UPD_DIR = 'fed-update'
MB = 1024 * 1024
MAX_BUNDLE_MB = 64
IDLE_POLL_SECONDS = 15
IDLE_MAX_SECONDS = 6 * 3600

URGENCIES = ('critical', 'normal', 'optional')
RESTARTS = ('web-only', 'full')
URGENCY_LABELS = {
    'critical': '紧要：打断忙时任务，立即应用',
    'normal': '常规：对方忙时等空闲自动应用',
    'optional': '可缓：对方忙时等空闲自动应用',
}


def summaryBinding(summary, build=None):
    """摘要声明 build 与当前构建的关系；build 缺失/不一致都算过期。"""
    current = str(meta.BUILD if build is None else build or '').strip()
    declared = str((summary or {}).get('build') or '').strip()
    reason = ''
    if not declared:
        reason = 'update-summary.json 未绑定 build（摘要可能属于旧构建）'
    elif declared != current:
        reason = 'update-summary.json build=%s 与当前构建 %s 不一致' % (declared, current)
    return {'build': current, 'summaryBuild': declared,
            'summaryStale': bool(reason), 'summaryReason': reason}

def currentSummary(baseDir=None):
    """本机更新摘要；build 取当前运行构建，summaryBuild 保留文件原声明。"""
    path = os.path.join(baseDir or meta.BASE_DIR, 'update-summary.json')
    try:
        with io.open(path, encoding='utf-8') as f:
            data = json.load(f)
        summary = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        summary = {}
    summary = dict(summary)
    summary.update(summaryBinding(summary))
    return summary

def validate(summary):
    """部署门禁与打包前的同一把尺子；返回错误文本，'' = 合格。"""
    if not isinstance(summary, dict):
        return '必须是 JSON 对象'
    bound = summary.get('build')
    if bound is not None and (not isinstance(bound, str) or len(bound) > 100
                              or (bound and not bound.strip())):
        return 'build 必须是长度 ≤100 的字符串（省略或空字符串兼容旧格式）'
    title = str(summary.get('title') or '').strip()
    if len(title) < 4:
        return '缺 title（或太短，≥4 字）'
    text = str(summary.get('summary') or '').strip()
    if len(text) < 8:
        return '缺 summary（或太短，≥8 字）'
    if summary.get('urgency') not in URGENCIES:
        return 'urgency 必须是 %s 之一' % (URGENCIES,)
    if summary.get('restart') not in RESTARTS:
        return 'restart 必须是 %s 之一' % (RESTARTS,)
    changes = summary.get('changes')
    if not isinstance(changes, list) or not changes:
        return 'changes 必须是非空数组'
    return ''

def pendingFromForm(form, build, commit='', dirty=False):
    """推送方带来的摘要字段收敛成 status 里的 pending 条目（都可选，
    缺省 normal/web-only——摘要正文以包里的 update-summary.json 为准）。"""
    urgency = str(form.get('urgency') or '').strip().lower()
    if urgency not in URGENCIES:
        urgency = 'normal'
    restart = str(form.get('restart') or '').strip().lower()
    if restart not in RESTARTS:
        restart = 'web-only'
    dirty = dirty is True or str(form.get('dirty') or '').strip().lower() == 'true'
    return {'build': str(build or ''), 'commit': str(commit or ''),
            'dirty': dirty, 'title': str(form.get('title') or '')[:200],
            'urgency': urgency, 'restart': restart,
            'summaryText': str(form.get('summaryText') or '')[:600]}


def updDir():
    path = os.path.join(config.stateDir(), UPD_DIR)
    os.makedirs(path, exist_ok=True)
    return path

def statusPath():
    return os.path.join(updDir(), 'status.json')

def readStatus():
    try:
        with io.open(statusPath(), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}

def writeStatus(**fields):
    """web 进程侧写状态（fed_apply 落盘器用它自己的 log() 合并写同一份）。"""
    state = readStatus()
    state.update(fields)
    state['updatedAt'] = time.strftime('%Y-%m-%d %H:%M:%S')
    tmp = statusPath() + '.tmp'
    try:
        with io.open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(state, ensure_ascii=False, indent=1))
        os.replace(tmp, statusPath())
    except OSError:
        pass


def enabled():
    """config.federationUpdate（缺省 False：默认收包 = 默认被远程改代码）。"""
    return config.load().get('federationUpdate') is True

def source():
    return str(config.load().get('updateSource') or '').strip()

def saveCfg(**changes):
    """config.py 有行数预算（存量只减不增），两个联邦更新键的读写放这里；
    走 config.load/_save 是同一份 mtime 缓存，改完即时生效。"""
    cfg = config.load()
    cfg.update(changes)
    config._save(cfg)      # noqa: PLC2701 同包复用配置写回

def sha256File(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 * MB), b''):
            h.update(chunk)
    return h.hexdigest()

def download(sourceUrl, dest):
    """成员自拉：源可以是 GitHub zipball 直链，写盘并返回 sha256。"""
    limit = MAX_BUNDLE_MB * MB
    h = hashlib.sha256()
    size = 0
    with requests.get(sourceUrl, stream=True, timeout=(10, 300),
                      allow_redirects=True) as r:
        if r.status_code != 200:
            raise ValueError('下载失败 HTTP %d' % r.status_code)
        with open(dest, 'wb') as f:
            for chunk in r.iter_content(256 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > limit:
                    raise ValueError('包超过 %dMB' % MAX_BUNDLE_MB)
                h.update(chunk)
                f.write(chunk)
    return h.hexdigest()

def runHelper(zipPath, build):
    """以脱离进程启动落盘器：它要杀掉当前 web 进程，不能跑在请求里。"""
    helper = os.path.join(meta.BASE_DIR, 'tools', 'fed_apply.py')
    if not os.path.isfile(helper):
        return None, '缺少 tools/fed_apply.py（成员装的是老版本，先手动更新一次）'
    logPath = os.path.join(updDir(), 'apply.log')
    cmd = [sys.executable, helper, '--zip', zipPath, '--build', build,
           '--root', meta.BASE_DIR, '--state-dir', config.stateDir(),
           '--health-url', 'http://127.0.0.1:%d/api/auth/status' % config.getPort(),
           '--kill-pid', str(os.getpid())]
    flags = 0x00000008 | 0x00000200 if os.name == 'nt' else 0   # DETACHED | NEW_GROUP
    with open(logPath, 'ab') as fh:
        proc = subprocess.Popen(cmd, cwd=config.stateDir(), stdin=subprocess.DEVNULL,
                                stdout=fh, stderr=subprocess.STDOUT,
                                close_fds=True, creationflags=flags)
    return proc, ''


def inflightCount():
    """在飞回合数（status=running 且有活客户端）。

    不能用 tasks_store.repo.runningCount()：running 是内存字典，崩溃/被杀
    的执行会话会留下陈旧条目，runningCount 永远 > 0——成员侧更新就永远等
    不到空闲（反馈 f5f8cb8e：i7 从 11-25 起两次推送都 deferred，实际任务全是
    closed）。口径与部署排空 task_drain 一致。"""
    from modules import task_drain
    return len(task_drain.snapshot())

def watchIdle(build):
    """等空闲 → 交给落盘器。每 15s 看一眼在飞回合数，最多等 6 小时；
    超时只报失败、包留着，不悄悄应用也不丢包。"""
    deadline = time.time() + IDLE_MAX_SECONDS
    idle = False
    while time.time() < deadline:
        time.sleep(IDLE_POLL_SECONDS)
        try:
            if inflightCount() == 0:
                idle = True
                break
        except Exception:               # 状态读写抖动一轮再看
            continue
    if not idle:
        writeStatus(state='failed',
                    message='等空闲超时（%d 分钟）：包还在 incoming.zip，'
                            '空闲后重新推送即可' % (IDLE_MAX_SECONDS // 60))
        return
    writeStatus(state='running', message='已空闲，开始应用更新')
    proc, why = runHelper(os.path.join(updDir(), 'incoming.zip'), build)
    if proc is None:
        writeStatus(state='failed', message=why)

def resumeIfWaiting():
    """web 重启后接回 waiting-idle 的更新（包和状态都在盘上，不会丢）。"""
    st = readStatus()
    if st.get('state') != 'waiting-idle':
        return
    if not os.path.isfile(os.path.join(updDir(), 'incoming.zip')):
        return
    pending = st.get('pending') or {}
    threading.Thread(target=watchIdle, args=(str(pending.get('build') or ''),),
                     daemon=True).start()

def _resumeSoon():
    time.sleep(10)                      # 等端口起来再判断，别和启动赛跑
    try:
        resumeIfWaiting()
    except Exception as exc:            # 接回失败不拦启动
        _log.warning('resume waiting update failed: %s', exc)


@blueprint.route('/api/federation/update/info', methods=['GET'])
def memberInfo():
    return jsonify({'enabled': enabled(), **meta.versionFields(),
                    'installDir': meta.BASE_DIR,
                    'canApply': os.path.isfile(os.path.join(meta.BASE_DIR, 'tools',
                                                           'fed_apply.py')),
                    'maxBundleMB': MAX_BUNDLE_MB,
                    'applied': currentSummary(),
                    'pending': (readStatus().get('pending') or {})})

@blueprint.route('/api/federation/update/status', methods=['GET'])
def memberStatus():
    state = readStatus()
    state.update(meta.versionFields())
    state['enabled'] = enabled()
    return jsonify(state)

@blueprint.route('/api/federation/update', methods=['POST'])
def memberReceive():
    """成员收包（中枢推送）或自拉（source=URL）。

    摘要字段（title/urgency/summaryText/restart）随表单带来，记进 status
    的 pending；urgency != critical 且有任务在跑 → 只存包、记 waiting-idle，
    watchIdle 等空闲后自动应用——不分轻重缓急就打断工作，不是更新的正确
    姿势（主人 2026-11-19）。"""
    if not enabled():
        return jsonify({'error': '本机未开启联邦更新（config.json 的 '
                                 'federationUpdate=true）；这是别人的机器代码，'
                                 '默认关'}), 403
    state = readStatus().get('state')
    if state == 'running':
        return jsonify({'error': '上一轮更新还在进行', 'status': readStatus()}), 409
    if state == 'waiting-idle':
        return jsonify({'error': '上一轮更新在等空闲（包已收下，空闲后自动应用）；'
                                 '不要重复推', 'status': readStatus()}), 409

    want = (request.form.get('sha256') or request.args.get('sha256') or '').strip().lower()
    sourceUrl = (request.form.get('source') or request.args.get('source') or '').strip()
    zpath = os.path.join(updDir(), 'incoming.zip')
    try:
        if sourceUrl:
            got = download(sourceUrl, zpath)
        else:
            f = request.files.get('file')
            if f is None:
                return jsonify({'error': '缺 file（推送）或 source（自拉）'}), 400
            f.save(zpath)
            got = sha256File(zpath)
    except (OSError, ValueError) as exc:
        return jsonify({'error': '收包失败: %s' % exc}), 400

    form = dict(request.form)
    form.setdefault('build', request.args.get('build') or '')
    body, code = apply_bundle(zpath, form, want, got,
                              request.remote_addr or '',
                              request.headers.get('X-Deskport-From', ''))
    return jsonify(body), code

def apply_bundle(zpath, form, want='', got='', remote_addr='', from_name=''):
    build = str(form.get('build') or '').strip()
    want = str(form.get('sha256') or want or '').strip().lower()
    if want and got and got != want:
        os.remove(zpath) if os.path.isfile(zpath) else None
        return {'error': '包校验不符: 期望 %s, 实收 %s' % (want, got)}, 400
    try:
        with zipfile.ZipFile(zpath) as z:
            manifest = json.loads(z.read('_manifest.json').decode('utf-8'))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        return {'error': '不是有效的 Deskport 更新包: %s' % exc}, 400
    if not build:
        build = str(manifest.get('build') or '')
    commit = str(form.get('commit') or manifest.get('commit') or '').strip()
    dirty = form.get('dirty') or manifest.get('dirty') or False
    dirty = dirty is True or str(dirty).strip().lower() == 'true'
    codeRev = commit + ('-dirty' if commit and dirty else '')

    pending = pendingFromForm(form, build, commit, dirty)
    busy = pending['urgency'] != 'critical' and inflightCount() > 0
    if busy:
        writeStatus(state='waiting-idle', pending=pending,
                    message='有任务在跑：等空闲后自动应用（critical 才会打断）')
        threading.Thread(target=watchIdle, args=(build,), daemon=True).start()
        events.log('files.federation.update', '联邦更新', 'deferred',
                   'build=%s 忙，等空闲（%s）' % (build, pending['urgency']),
                   remote_addr)
        return {'accepted': True, 'build': build, 'commit': commit,
                'codeRev': codeRev, 'dirty': dirty, 'deferred': True,
                'reason': URGENCY_LABELS[pending['urgency']]}, 202

    writeStatus(pending=pending)
    proc, why = runHelper(zpath, build)
    if proc is None:
        writeStatus(state='failed', message=why)
        return {'error': why}, 400
    events.log('files.federation.update', '联邦更新', 'ok',
               'build=%s pid=%d from=%s' % (build, proc.pid,
                                            from_name),
               remote_addr)
    return {'accepted': True, 'build': build, 'commit': commit,
            'codeRev': codeRev, 'dirty': dirty,
            'helperPid': proc.pid}, 202

def receive_offer(payload, hub_base):
    """WS update.offer: 成员出站拉包 (一次性下载令牌在签名帧内), 校验后
    复用 apply_bundle 落盘/缓应用。返回 dict 给 Hub 回报。"""
    if not enabled():
        return {'accepted': False, 'code': 403,
                'error': '本机未开启联邦更新'}
    if readStatus().get('state') in ('running', 'waiting-idle'):
        return {'accepted': False, 'code': 409, 'error': '上一轮更新进行中'}
    path = str(payload.get('downloadPath') or '')
    if not hub_base or not path.startswith('/api/federation/update/bundle'):
        return {'accepted': False, 'code': 400, 'error': 'downloadPath 无效'}
    zpath = os.path.join(updDir(), 'incoming.zip')
    try:
        with requests.get(hub_base.rstrip('/') + path, stream=True,
                          headers={'X-Deskport-Download-Token':
                                   str(payload.get('downloadToken') or '')},
                          timeout=(10, 300)) as r:
            if r.status_code != 200:
                return {'accepted': False, 'code': r.status_code,
                        'error': '拉包失败 HTTP %d' % r.status_code}
            size = 0
            with open(zpath, 'wb') as f:
                for chunk in r.iter_content(256 * 1024):
                    size += len(chunk)
                    if size > MAX_BUNDLE_MB * MB:
                        return {'accepted': False, 'code': 413,
                                'error': '包超过 %dMB' % MAX_BUNDLE_MB}
                    f.write(chunk)
    except requests.RequestException as exc:
        return {'accepted': False, 'code': 502, 'error': '拉包失败: %s' % exc}
    got = sha256File(zpath)
    body, code = apply_bundle(zpath, payload, payload.get('sha256') or '',
                              got, '', 'hub-ws')
    body = dict(body, code=code)
    return body

def register(app):
    app.register_blueprint(blueprint)
    threading.Thread(target=_resumeSoon, daemon=True).start()
