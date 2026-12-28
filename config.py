# -*- coding: utf-8 -*-
r"""配置模块 — 端口/密码 + 状态目录

设计（v2 环境实测教训）：
    - config.json 在项目根：字段 port / password / stateDirName(可选)
    - SSH 运行时状态（主机/凭据/known_hosts）在 %APPDATA%\<stateDirName>\：
      项目目录会被本机安全/清理进程周期性删文件（.run/ssh_hosts.json/
      run.log 均消失过），用户数据目录不受影响
    - 不用环境变量
    - stateDirName 用于 dev/prod 双实例隔离（dev 设 web-platform-dev），
      缺省 web-platform 保持单实例行为不变
"""
import json
import os
import re
import secrets
import threading
import time
from urllib.parse import urlparse

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
MODEL_PROBE_TIMEOUT_SEC, MODEL_PROBE_TIMEOUT_MIN_SEC, MODEL_PROBE_TIMEOUT_MAX_SEC = 30, 5, 600
DEFAULTS = {'port': 6789, 'password': '', 'stateDirName': 'web-platform',
            'inboxEnabled': False, 'brandName': 'Deskport',
            'modelProbeTimeoutSec': MODEL_PROBE_TIMEOUT_SEC}

def getRemotes():
    """联邦远端列表；策略缺省 terminal=true, apps=[], files=false。"""
    raw = load().get('remotes')
    if not isinstance(raw, list): return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rid = str(item.get('id') or '').strip()
        base = str(item.get('base') or '').strip().rstrip('/')
        transport = 'ws' if item.get('transport') == 'ws' else 'pull'
        if not re.match(r'^[a-z0-9_-]{1,20}$', rid): continue
        if transport == 'pull' and not base.startswith(('http://', 'https://')): continue
        apps, models = _strList(item.get('apps')), _strList(item.get('models'))
        out.append({'id': rid,
                    'name': str(item.get('name') or rid)[:24],
                    'base': base,
                    'token': str(item.get('token') or ''),
                    'terminal': item.get('terminal', True) is not False,
                    'apps': apps,
                    'files': item.get('files', False) is True,
                    'filesWrite': item.get('files', False) is True and item.get('filesWrite', False) is True,
                    'models': models,
                    'model': str(item.get('model') or '').strip(),
                    'maxRunning': _nodeMaxRunning(item.get('maxRunning')),
                    'transport': transport,
                    'publicKey': str(item.get('publicKey') or '')})
    return out

def getFederationToken():
    r"""联邦模式: 持有此 token 的调用方 (其他 Deskport) 免登录访问本机 API。"""
    return str(load().get('federationToken') or '')
def getAnnounceToken():
    """公告专用令牌: 只放行 POST /api/agent/announce (部署预告), 非全权。"""
    return str(load().get('announceToken') or '').strip()
_cache = {'mtime': None, 'data': None}
_cacheLock = threading.Lock()

def load():
    """读取配置; 缺失/损坏回退默认值。按 mtime 缓存, 改 config.json 仍即时生效。"""
    try:
        mtime = os.stat(CONFIG_PATH).st_mtime_ns
    except OSError:
        mtime = None
    with _cacheLock:
        if mtime is not None and _cache['mtime'] == mtime and _cache['data'] is not None:
            return dict(_cache['data'])
    try:
        with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg = dict(DEFAULTS)
            cfg.update(data)
            with _cacheLock:
                _cache['mtime'] = mtime
                _cache['data'] = cfg
            return dict(cfg)
    except (OSError, ValueError):
        pass
    return dict(DEFAULTS)

def getPort():
    try:
        port = int(load().get('port'))
    except (TypeError, ValueError):
        return DEFAULTS['port']
    return port if 1 <= port <= 65535 else DEFAULTS['port']

def getPassword():
    return load().get('password') or ''

def _save(cfg):
    """原子写回 config.json 并失效缓存（mtime 精度不够时也能即时生效）。"""
    from modules import state
    state.atomicWriteJson(CONFIG_PATH, cfg)
    with _cacheLock:
        _cache['mtime'] = None
        _cache['data'] = None

def setPassword(newPassword):
    """原子写回 config.json (保留其他键)。"""
    cfg = load()
    cfg['password'] = newPassword
    _save(cfg)

def getAgentTokens():
    r"""智能体 API 令牌列表; 每项 {id, name, tokenHash(SHA-256), ...}。缺省空。"""
    return [t for t in load().get('agentTokens') or [] if isinstance(t, dict)]

_agentTokensLock = threading.RLock()
def setAgentTokens(tokens):
    with _agentTokensLock:
        cfg = load(); cfg['agentTokens'] = list(tokens); _save(cfg)
def appendAgentToken(row):
    """原子追加 agentToken (读-改-写同锁, 防并发签发互相覆盖)。"""
    with _agentTokensLock:
        cfg = load()
        rows = [t for t in cfg.get('agentTokens') or [] if isinstance(t, dict)]
        rows.append(dict(row)); cfg['agentTokens'] = rows; _save(cfg)
        return row
def replaceAgentTokens(removeIds, row):
    """锁下原子吊销 removeIds 并追加 row, 返回被吊销 id 列表。"""
    remove = {str(x) for x in (removeIds or []) if str(x or '')}
    with _agentTokensLock:
        cfg = load()
        rows = [t for t in cfg.get('agentTokens') or [] if isinstance(t, dict)]
        revoked = [str(t['id']) for t in rows if t.get('id') and str(t['id']) in remove]
        rows = [t for t in rows if not (t.get('id') and str(t['id']) in remove)]
        rows.append(dict(row)); cfg['agentTokens'] = rows; _save(cfg)
        return revoked

def getBrandName():
    r"""界面品牌名；缺省 Deskport，最长 24 字符。"""
    return str(load().get('brandName') or 'Deskport').strip()[:24] or 'Deskport'

def setBrandName(name):
    """写回品牌名（保留其他配置键）。"""
    cfg = load()
    cfg['brandName'] = name
    _save(cfg)

def getIdleTimeoutSeconds():
    r"""无人附着会话的回收宽限期(秒)。terminalIdleTimeoutHours=0 或缺失 = 永不回收。"""
    try:
        hours = float(load().get('terminalIdleTimeoutHours', 0) or 0)
    except (TypeError, ValueError):
        return 0
    return max(0.0, hours) * 3600

def _dirList(value):
    if not isinstance(value, list):
        return []
    return [p for p in value if isinstance(p, str) and p.strip()]

def getWorkDirs():
    r"""AI 落点判断的常用工作目录; 缺省用用户主目录与 Documents（存在才纳入）。"""
    dirs = _dirList(load().get('workDirs'))
    if not dirs:
        home = os.path.expanduser('~')
        dirs = [home, os.path.join(home, 'Documents')]
    return [p for p in dirs if os.path.isdir(p)]

def getFallbackDir():
    r"""低置信度兜底目录; 缺失 = <第一个工作目录>\默认工作空间。"""
    path = load().get('fallbackDir')
    if isinstance(path, str) and path.strip():
        return path
    work = getWorkDirs()
    return os.path.join(work[0], '默认工作空间') if work else ''

def getDirNotes():
    notes = load().get('dirNotes')
    return notes if isinstance(notes, dict) else {}

def getAiCommand():
    return str(load().get('aiCommand') or '').strip()

def getDecisionApiKey():
    return str(load().get('decisionApiKey') or '').strip()


def getSessiondUrl(kind='local'):
    r"""会话守护进程地址；缺省 6791/6792。没有"退回 web 进程内"的兜底：
    兜底会让升级重启连带杀掉全部本地会话（2026-11-17 事故）。"""
    key = 'sessiondUrl' if kind == 'local' else 'sshSessiondUrl'
    raw = str(load().get(key) or '').strip().rstrip('/')
    if raw:
        return raw
    return 'http://127.0.0.1:6791' if kind == 'local' else 'http://127.0.0.1:6792'


def getAgentNodes():
    """远端智能体节点列表: [{name, url, token, via, remote, models, model, maxRunning}]。

    name 显示用；url 是 agent node 的 base；token 为 node 的 X-Agent-Token；
    maxRunning（批次 P，缺省 None）= 该执行点并发 running 上限（0=不限），
    未声明继承 taskMaxRunning。via 是 SSH 主机 id：给出时请求经 SSH 隧道
    转发到 remote（缺省 127.0.0.1:<url端口>），用于端口被防火墙过滤的内网机器。
    """
    raw = load().get('agentNodes')
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()
        url = str(item.get('url') or '').strip().rstrip('/')
        if not name or len(name) > 24 or not url.startswith(('http://', 'https://')):
            continue
        out.append({'name': name,
                    'url': url,
                    'token': str(item.get('token') or ''),
                    'via': str(item.get('via') or '').strip(),
                    'remote': str(item.get('remote') or '').strip(),
                    'models': _strList(item.get('models')),
                    'model': str(item.get('model') or '').strip(),
                    'maxRunning': _nodeMaxRunning(item.get('maxRunning'))})
    return out


_agentNodesLock = threading.RLock()


def setAgentNodes(nodes):
    """写回远端执行点列表（保留其他配置键，原子写并热读生效）。"""
    with _agentNodesLock:
        cfg = load()
        cfg['agentNodes'] = list(nodes)
        _save(cfg)


def _strList(raw):
    """配置里的模型白名单：字符串数组，去空去重。"""
    if not isinstance(raw, list):
        return []
    seen = []
    for item in raw:
        text = str(item or '').strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def _nodeMaxRunning(raw):
    """执行点声明的并发 running 上限（批次 P）：整数 ≥0 才认，否则 = 不声明（继承缺省）。"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def getSessiondPort(kind='local'):
    """守护进程监听端口：配置 URL 的端口优先，否则用默认 6791/6792。"""
    default = 6791 if kind == 'local' else 6792
    try:
        return urlparse(getSessiondUrl(kind) or '').port or default
    except ValueError:
        return default

def _sharedToken(path):
    """令牌文件原子创建 + 重试读取；web 与对应服务各自独立持有。"""
    if not os.path.isfile(path):
        try:
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            with open(path, 'x', encoding='utf-8') as f:
                f.write(secrets.token_hex(24))
                f.flush()
                os.fsync(f.fileno())
        except (FileExistsError, OSError):
            pass
    for _ in range(20):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                token = f.read().strip()
            if token:
                return token
        except OSError:
            pass
        time.sleep(0.02)
    return ''


def getSessiondToken(kind='local'):
    r"""web 与对应 front 的共享令牌; 首次调用原子创建, 两个服务各自独立。"""
    return _sharedToken(statePath('sessiond_token_' + kind))


def sessiondBrokerPortPath(kind='local'):
    """local/ssh broker 的端口文件路径。"""
    return statePath('sessiond-brokers/' + kind + '.port')


def getSessiondBrokerToken(kind='local'):
    r"""front 与对应 broker 的共享令牌; 首次调用原子创建, 两个 broker 各自独立。"""
    return _sharedToken(statePath('sessiond_broker_token_' + kind))


def getAgentNodeToken():
    r"""本机智能体节点共享令牌；与 agent_node --token-file 读同一文件。

    路径固定在 node 自己的数据目录（~/.deskport-agent-node/token），
    不随 stateDirName 变化 —— 本机 node 是 dev/prod 共享的单例服务。
    """
    return _sharedToken(os.path.join(os.path.expanduser('~'),
                                     '.deskport-agent-node', 'token'))


def getLocalAgentNode():
    """本机智能体节点（local 任务的托管者）；localAgentNodePort=0 表示未启用。
    返回与 agentNodes 条目同构的 dict（无 via，本机直连），None = 未启用。"""
    try:
        port = int(load().get('localAgentNodePort') or 0)
    except (TypeError, ValueError):
        return None
    if port <= 0:
        return None
    return {'name': 'local', 'url': 'http://127.0.0.1:%d' % port,
            'token': getAgentNodeToken(), 'via': '', 'remote': '',
            'models': _strList(load().get('localAgentNodeModels')),
            'model': str(load().get('localAgentNodeModel') or '').strip(),
            'maxRunning': _nodeMaxRunning(load().get('localAgentNodeMaxRunning'))}


def getLocalAgentNodePort():
    try:
        return int(load().get('localAgentNodePort') or 0)
    except (TypeError, ValueError):
        return 0


def normalizeModelProbeTimeoutSec(value):
    """模型探测超时（秒）：5–600 整数；非法值抛 ValueError。"""
    if value is None:
        return MODEL_PROBE_TIMEOUT_SEC
    if isinstance(value, bool):
        raise ValueError('modelProbeTimeoutSec 必须是 %d–%d 的整数'
                         % (MODEL_PROBE_TIMEOUT_MIN_SEC, MODEL_PROBE_TIMEOUT_MAX_SEC))
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise ValueError('modelProbeTimeoutSec 必须是 %d–%d 的整数'
                         % (MODEL_PROBE_TIMEOUT_MIN_SEC, MODEL_PROBE_TIMEOUT_MAX_SEC))
    if isinstance(value, float) and value != seconds:
        raise ValueError('modelProbeTimeoutSec 必须是 %d–%d 的整数'
                         % (MODEL_PROBE_TIMEOUT_MIN_SEC, MODEL_PROBE_TIMEOUT_MAX_SEC))
    if not MODEL_PROBE_TIMEOUT_MIN_SEC <= seconds <= MODEL_PROBE_TIMEOUT_MAX_SEC:
        raise ValueError('modelProbeTimeoutSec 必须是 %d–%d 的整数'
                         % (MODEL_PROBE_TIMEOUT_MIN_SEC, MODEL_PROBE_TIMEOUT_MAX_SEC))
    return seconds


def getModelProbeTimeoutSec():
    """生效的模型探测超时（秒）；缺省/非法配置回退 30 秒。"""
    try:
        return normalizeModelProbeTimeoutSec(load().get('modelProbeTimeoutSec'))
    except ValueError:
        return MODEL_PROBE_TIMEOUT_SEC


def getTaskPermissionTimeoutSec():
    """任务审批挂起的超时秒数（反馈 R4-2：默认 ≥30 分钟，0=不超时）。"""
    value = load().get('taskPermissionTimeoutSec')
    if value is None:
        return 1800
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 1800


def getTaskMaxRunning():
    """并发 running 任务上限（R4-9）：缺省 8，0=不限；load 按 mtime 热读，改
    config.json 即时生效。负数/非法回退缺省（避免手滑 -1 变成"不限"）。批次 P
    起它是「未声明执行点的缺省值」，按节点上限见 tasks_runner.limitFor。"""
    value = _nodeMaxRunning(load().get('taskMaxRunning'))
    return 8 if value is None else value


def getLeadWakeMergeSec():
    """托管唤醒的合并窗口（批次 P3，秒）：缺省 20，0=立即。

    最老未投递条目的年龄达到窗口才唤醒托管主管——避免每个下属结束都唤醒它
    一次；human 条目（用户说的话）走立即旁路，不受窗口限制。负数回退缺省。
    """
    value = load().get('leadWakeMergeSec')
    if value is None:
        return 20
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 20
    return value if value >= 0 else 20


def getLeadIdleSec():
    """主管无动静提示阈值（批次 P3，设计 §4 防呆，秒）：缺省 900，0=关闭。

    主管有下属在跑、却老于这个阈值没有任何事件 → 收件箱一条 notice；同一
    主管每阈值最多一条。负数回退缺省。
    """
    value = load().get('leadIdleSec')
    if value is None:
        return 900
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 900
    return value if value >= 0 else 900


def getLeadResponseSec():
    """主管反应超时提醒阈值（批次 L L1，秒）：缺省 600，0=关闭。

    收件箱里下属消息（report/failure/escalation/human/question）超过这个
    阈值既没投递也没被读 → 往该主管 down 方向写一条 notice，指挥台「等你
    处理」因此可见；同一主管每阈值最多一条。负数回退缺省。
    """
    value = load().get('leadResponseSec')
    if value is None:
        return 600
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 600
    return value if value >= 0 else 600


def getAutoResumeAfterRestart():
    """重启后自动续接开关（批次 L L3）：缺省开，显式 false 才关。"""
    return load().get('autoResumeAfterRestart', True) is not False


def getToolStallSec():
    """工具调用无事件报警阈值（批次 L L4，秒）：缺省 900，0=关闭。

    任务 running 且当前工具调用超过这个阈值没有任何事件 → 一条 status 事件
    + 主管收件箱 failure（无主管的进指挥台「等你处理」）。负数回退缺省。
    """
    value = load().get('toolStallSec')
    if value is None:
        return 900
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 900
    return value if value >= 0 else 900


def getLeadApprovalGraceSec():
    """主管审批限期（批次 A，秒）：缺省 300，0=不限期（一直等用户）。

    下属的审批请求先上交主管（收件箱 escalation + 立即唤醒）；期限内没决定
    → 审批仍挂着不自动拒绝，同时上交用户（「等你处理」按 pendingPermission
    列出），并往收件箱补一条 notice。负数回退缺省。
    """
    value = load().get('leadApprovalGraceSec')
    if value is None:
        return 300
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 300
    return value if value >= 0 else 300


def getPhoneUploadDir():
    r"""手机分享上传的落盘根目录; 缺失 = <fallbackDir>\手机上传。"""
    path = load().get('phoneUploadDir')
    if isinstance(path, str) and path.strip():
        return path
    fallback = getFallbackDir()
    return os.path.join(fallback, '手机上传') if fallback else ''


def getPhoneUploadMaxMB():
    r"""手机上传单文件上限(MB); 缺省 0 = 不限制, 非法/负数回退不限制。"""
    value = load().get('phoneUploadMaxMB')
    if value is None:
        return 0
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 0
    if value == 0:
        return 0
    return value if value > 0 else 0


UPLOAD_TARGET_BUILTIN_ID = 'phone'


def getUploadTargets():
    r"""上传目标白名单: 内置 phone（=phoneUploadDir, 不可删）+ config
    uploadTargets 扩展 [{id, name, path}]。非法/重复条目跳过。path 仅
    服务端落盘用, 下发给 App 的只有 id 和 name（契约: 路径不出网）。"""
    out = [{'id': UPLOAD_TARGET_BUILTIN_ID, 'name': '手机上传',
            'path': getPhoneUploadDir() or ''}]
    seen = {UPLOAD_TARGET_BUILTIN_ID}
    raw = load().get('uploadTargets')
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            tid = str(item.get('id') or '').strip()
            name = str(item.get('name') or '').strip()
            path = str(item.get('path') or '').strip()
            if not re.match(r'^[a-z0-9_-]{1,20}$', tid) or tid in seen:
                continue
            if not name or len(name) > 24 or \
                    any(c in name for c in '<>"\'\r\n\t'):
                continue
            if not os.path.isabs(path) or len(path) > 500:
                continue
            seen.add(tid)
            out.append({'id': tid, 'name': name, 'path': path})
    return out


def setUploadTargets(targets):
    """写回自定义上传目标（保留其他配置键）。phone 是内置目标, 不入配置。"""
    cfg = load()
    cfg['uploadTargets'] = [t for t in targets
                            if str(t.get('id') or '') != UPLOAD_TARGET_BUILTIN_ID]
    _save(cfg)


def isInboxEnabled():
    r"""收件箱扫描开关；缺省关闭，需在设置页显式开启。"""
    return bool(load().get('inboxEnabled'))


def isHandbookEnabled():
    r"""公开接入手册开关；缺省开启，显式 false 才关闭（端点 404）。"""
    return load().get('handbookEnabled', True) is not False


def defaultInboxDirs():
    r"""软件默认的收件箱目录：只使用用户主目录下的常见位置，不扫描本机其他盘。"""
    home = os.path.expanduser('~')
    candidates = [
        os.path.join(home, 'Downloads'),
        os.path.join(home, 'Desktop'),
        os.path.join(home, 'Documents', 'WeChat Files'),
        os.path.join(home, 'Documents', 'xwechat_files'),
        os.path.join(home, 'Documents', 'Tencent Files'),
        os.path.join(home, 'QQ_FILES'),
    ]
    out = []
    for path in candidates:
        if os.path.isdir(path) and path not in out:
            out.append(path)
    return out


def getInboxDirs():
    r"""收件箱观察目录。关闭时返回空列表；开启且未配置时用软件默认目录。
    手机上传目录自动并入——手机分享的文件直接进收件箱（评估 §5）。"""
    if not isInboxEnabled():
        return []
    dirs = _dirList(load().get('inboxDirs'))
    if not dirs:
        dirs = defaultInboxDirs()
    phone = getPhoneUploadDir()
    if phone and os.path.isdir(phone) and phone not in dirs:
        dirs.append(phone)
    return [p for p in dirs if os.path.isdir(p)]


def setInboxSettings(enabled, dirs):
    """写回收件箱开关与目录（保留其他配置键）。"""
    cfg = load()
    cfg['inboxEnabled'] = bool(enabled)
    cfg['inboxDirs'] = list(dirs)
    _save(cfg)


def setFederationToken(token):
    """写回本机联邦令牌; 空串 = 不允许被其他 Deskport 联邦接入。"""
    cfg = load()
    cfg['federationToken'] = (token or '').strip()
    _save(cfg)


def setRemotes(remotes):
    """写回远端机器列表（保留其他配置键）; remotes 为 [{id,name,base,token}]。"""
    cfg = load()
    cfg['remotes'] = list(remotes)
    _save(cfg)


def setFederationRoots(roots):
    r"""写回成员端写根白名单; 空列表 = 联邦写一律拒绝（不是"不校验"）。"""
    cfg = load()
    cfg['federationRoots'] = list(roots)
    _save(cfg)


def stateDir():
    r"""SSH 运行时状态目录: %APPDATA%\<stateDirName> (自动创建; 名字取自 config.json)"""
    base = os.environ.get('APPDATA') or os.path.expanduser('~')
    name = load().get('stateDirName') or 'web-platform'
    path = os.path.join(base, str(name))
    os.makedirs(path, exist_ok=True)
    return path


def statePath(filename):
    return os.path.join(stateDir(), filename)


def getExternalApps():
    r"""外部应用反代挂载列表 (modules/external_proxy 用)。

    config.json 形如:
        "externalApps": {
          "yuanchuang": {
            "upstream": "http://127.0.0.1:8765",
            "prefix": "/yuanchuang",
            "mode": "namespace",
            "nav": {"label": "远窗", "icon": "plug"}
          }
        }
    mode: full (上游已配 web_prefix, 整站原样透传) | namespace (页面剥前缀,
    /_x/* 原样透传)。字段非法的条目跳过; 路由冲突在装配期由
    external_proxy.validatePrefix 拒绝。
    """
    raw = load().get('externalApps')
    if not isinstance(raw, dict):
        return []
    out = []
    for appId, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        appId = str(appId).strip()
        upstream = str(entry.get('upstream') or '').strip().rstrip('/')
        prefix = str(entry.get('prefix') or '').strip()
        mode = str(entry.get('mode') or 'namespace').strip().lower()
        if not appId or not prefix.startswith('/') or mode not in ('full', 'namespace'):
            continue
        if not upstream.startswith(('http://', 'https://')):
            continue
        nav = entry.get('nav') if isinstance(entry.get('nav'), dict) else {}
        label = str(nav.get('label') or appId).strip()[:24]
        icon = str(nav.get('icon') or 'plug').strip() or 'plug'
        out.append({'id': appId, 'upstream': upstream, 'prefix': prefix,
                    'mode': mode, 'label': label, 'icon': icon})
    return out
