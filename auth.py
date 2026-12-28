# -*- coding: utf-8 -*-
"""认证模块 — 会话登录守卫 + 登录限速"""
import hmac
import html
import secrets
import threading
from datetime import timedelta
import time
from urllib.parse import quote

from flask import g, request, session, redirect, jsonify

import config
from modules import events, leads_store
from modules.client_ip import clientIp

LOGIN_MAX_ATTEMPTS = 20
LOGIN_WINDOW_SECONDS = 60
LOGIN_OK_BURST_THRESHOLD = 5
LOGIN_OK_BURST_WINDOW = 60
# 未登录时仍可访问: 登录页 + 登录页自身依赖的静态资源
EXEMPT_PREFIXES = (
    '/login',
    '/api/auth/status',   # 未认证也要可访问: 终端页掉线探测依赖它
    '/api/agent/device/login',  # 设备登录: 凭密码换 upload 设备令牌(无 Cookie)
    '/api/agent/device/pair',   # 扫码配对: 凭一次性配对码换设备令牌(端点内验码+限速)
    '/api/agent/handbook',      # 公开接入手册: 令牌之前就要能读
    '/api/agent/tools',         # 公开工具箱: 手册指向的零依赖客户端/驱动/协作原则
    '/api/agent/skill.zip',     # 公开整包: 无令牌下一个 zip 拿全技能目录
    '/api/system/drain',        # 部署排空: 端点内自检(回环或网页会话), 远程匿名 403
    '/api/federation/join',     # 联邦邀请接入: 成员凭一次性邀请码敲门(端点内验码+限速)
    '/api/agent/cli/login/start',  # CLI 登录链接发起 (一次性码)
    '/api/agent/cli/login/poll',   # CLI 轮询换 token (一次性码, 用后即焚)
    '/cli/login',                  # 确认页 (页内查会话)
    '/api/federation/ws',       # 联邦 WS 反向通道: hello 帧 Ed25519 签名鉴权(端点内验签)
    '/api/federation/update/bundle',  # WS 成员拉包: 一次性下载令牌端点内校验
    '/assets/css/tokens.css',
    '/assets/css/login.css',
    '/manifest.webmanifest',
    '/favicon',
)

loginAttempts = {}
loginOkHits = {}
loginStatsCounter = {'ok': 0, 'fail': 0, 'locked': 0, 'repeatedBurst': 0}
loginAttemptsLock = threading.Lock()

# 受控内部联邦身份 (Gemini P0-1): WS 成员 task.call 在本进程内 dispatch
# /api/tasks* 时用, 不再伪造主人会话 (session authenticated)。密钥每进程
# 随机生成、只经 internalFederationHeaders() 在进程内传递, 从不落盘/出网,
# 外部请求无从伪造; authGuard 只对 /api/tasks* GET/POST 放行, actor 经
# X-Deskport-From 进 g.agentTokenName 审计 (联邦:ws:<actor>)。
INTERNAL_FEDERATION_HEADER = 'X-Deskport-Internal-Federation'
_INTERNAL_FEDERATION_SECRET = secrets.token_hex(32)
def internalFederationHeaders(actor):
    """进程内 dispatch 专用头: 内部密钥 + actor 来源 (审计留痕)。"""
    who = str(actor or 'hub').strip()[:120] or 'hub'
    return {INTERNAL_FEDERATION_HEADER: _INTERNAL_FEDERATION_SECRET,
            'X-Deskport-From': quote('ws:' + who, safe='')}
def isAuthenticated():
    return bool(session.get('authenticated'))
def isRateLimited(client_ip):
    now = time.time()
    with loginAttemptsLock:
        attempts = [t for t in loginAttempts.get(client_ip, [])
                    if now - t < LOGIN_WINDOW_SECONDS]
        loginAttempts[client_ip] = attempts
        return len(attempts) >= LOGIN_MAX_ATTEMPTS

def recordLoginFailure(client_ip):
    with loginAttemptsLock:
        loginAttempts.setdefault(client_ip, []).append(time.time())
        loginStatsCounter['fail'] += 1

def recordLoginSuccess(client_ip):
    """记录成功登录并检测同 IP 短时无 Cookie 复用高频重复登录。"""
    now = time.time()
    with loginAttemptsLock:
        hits = [t for t in loginOkHits.get(client_ip, []) if now - t < LOGIN_OK_BURST_WINDOW] + [now]
        loginOkHits[client_ip] = hits; loginStatsCounter['ok'] += 1
        burst = len(hits) > LOGIN_OK_BURST_THRESHOLD
        if burst: loginStatsCounter['repeatedBurst'] += 1
        return burst, len(hits)
def loginStats():
    with loginAttemptsLock: return dict(loginStatsCounter)

def safeNextTarget(nextTarget):
    if nextTarget and nextTarget.startswith('/') and not nextTarget.startswith('//'):
        return nextTarget
    return '/'

def _feedbackTokenAllowed(path, method):
    """智能体令牌在反馈系统里的边界（批次 F1，规格 §7.1）。

    放行：提交信封与附件、读自己的（mine/详情）、清未读、评论/确认/重开自己的。
    不放行：检索（GET /api/feedback）、待受理摘要、统计、PATCH 状态回写、删除
    ——这些是处理者（网页会话）独有；处理智能体的 feedback:triage 在 F3。
    「自己的」复核在 modules/feedback.py 各路由里做（令牌越权读别人 403）。
    """
    segs = [s for s in path.split('/') if s]        # ['api', 'feedback', ...]
    if len(segs) < 2 or segs[0] != 'api' or segs[1] != 'feedback':
        return False
    rest = segs[2:]
    if method == 'POST':
        if not rest or rest == ['attachments'] or rest == ['mine', 'read']:
            return True
        return len(rest) == 2 and rest[1] in ('comments', 'confirm', 'reopen')
    if method == 'GET':
        if rest == ['mine']:
            return True
        if len(rest) == 2 and rest[0] == 'attachments':
            return True
        # 单段 = 详情（<id>）；mine/attachments/stats/pending 这些保留段不算 id
        return len(rest) == 1 and rest[0] not in ('mine', 'attachments', 'stats', 'pending')
    return False

def renderLoginPage(errorMessage, nextTarget):
    errorHtml = '<p class="login-error">%s</p>' % errorMessage if errorMessage else ''
    with open('frontend/login.html', 'r', encoding='utf-8') as f:
        page = f.read()
    from modules import meta as metaModule
    page = page.replace('Deskport', html.escape(config.getBrandName()))
    return (page.replace('<!--ERROR-->', errorHtml)
                .replace('<!--NEXT-->', nextTarget)
                .replace('__BUILD__', metaModule.BUILD))

def _ticketGuard(ticket):
    """成员侧直连验票: 钉扎 Hub 公钥验签+member绑定+iss/exp+吊销,
    effectiveTier=min(票据档,actor档); read 只读, write/full 可 exec/task。"""
    from flask import jsonify
    try:
        from modules.federation.client import FederationClient  # noqa
        from modules.federation.ws import (RevocationStore, load_identity,
                                           normalize_scope,
                                           verify_direct_ticket)
        ident = load_identity()
        rev = RevocationStore(
            config.statePath('federation-revocations-member.json'))
        claims, why = verify_direct_ticket(
            ticket, ident.get('pinnedHubPublic'),
            normalize_scope(ident.get('scope')), rev,
            member_id=ident.get('memberId'))
    except Exception as exc:  # noqa: BLE001 验票异常 fail-closed
        return jsonify({'error': '票据校验失败: %s' % exc}), 403
    if claims is None:
        return jsonify({'error': why}), 403
    tier = claims.get('effectiveTier') or 'read'
    path = request.path
    if tier in ('read', 'read-only') and request.method != 'GET':
        return jsonify({'error': '直连票据档位 read 不可写'}), 403
    if not (path.startswith('/api/tasks') or path.startswith('/api/agent/')):
        return jsonify({'error': '直连票据只开放任务/agent 面'}), 403
    g.agentTokenName = claims.get('actor') or 'direct-ticket'
    g.agentOnBehalfOf = ''
    g.agentLead = ''
    g.directTicketTier = tier
    return None

def register(app):
    app.secret_key = hmac.new(
        (config.getPassword() or 'web-platform').encode(),
        b'session-key-v1', 'sha256').hexdigest()
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    try: days = max(1, min(30, int(config.load().get('sessionLifetimeDays', 7))))
    except (TypeError, ValueError): days = 7
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=days)

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        nextTarget = safeNextTarget(request.args.get('next') or request.form.get('next'))
        if isAuthenticated():
            return redirect(nextTarget)

        errorMessage = None
        if request.method == 'POST':
            clientIpAddr = clientIp(request)   # 反代后真实 IP 限速
            if isRateLimited(clientIpAddr):
                errorMessage = '尝试次数过多, 请稍后再试'
                with loginAttemptsLock: loginStatsCounter['locked'] += 1
                events.log('auth.login', clientIpAddr, 'locked', 'rate limited', clientIpAddr)
            else:
                password = request.form.get('password') or ''
                expect = config.getPassword()
                if expect and hmac.compare_digest(expect.encode(), password.encode()):
                    session.clear(); session['authenticated'] = True; session.permanent = True
                    burst, cnt = recordLoginSuccess(clientIpAddr)
                    events.log('auth.login', clientIpAddr, 'warn' if burst else 'ok',
                               ('repeated_login_no_cookie count=%d' % cnt) if burst else '', clientIpAddr)
                    resp = redirect(nextTarget); resp.headers['Cache-Control'] = 'no-store'
                    if burst: resp.headers['X-Deskport-Session-Hint'] = 'reuse-cookie'
                    return resp
                recordLoginFailure(clientIpAddr)
                events.log('auth.login', clientIpAddr, 'fail', 'bad password', clientIpAddr)
                errorMessage = '密码错误'

        return renderLoginPage(errorMessage, nextTarget)

    @app.route('/logout')
    def logout():
        session.clear()
        return redirect('/login')

    @app.route('/api/auth/password', methods=['POST'])
    def changePassword():
        """单用户改密: 校验当前密码 → 写 config.json → 换 secret_key 并清会话。"""
        if not isAuthenticated():
            return jsonify({'error': 'unauthorized'}), 401
        data = request.get_json(force=True, silent=True) or {}
        current = data.get('current') or ''
        newPassword = data.get('new') or ''
        if len(newPassword) < 6:
            return jsonify({'error': '新密码至少 6 位'}), 400
        if len(newPassword) > 128:
            return jsonify({'error': '新密码过长'}), 400
        if not hmac.compare_digest(config.getPassword().encode(), current.encode()):
            return jsonify({'error': '当前密码不正确'}), 403
        config.setPassword(newPassword)
        # secret_key 由密码派生: 更新后所有旧会话立即失效
        app.secret_key = hmac.new(newPassword.encode(), b'session-key-v1',
                                  'sha256').hexdigest()
        session.clear()
        return jsonify({'ok': True, 'relogin': True})

    @app.route('/api/auth/status')
    def authStatus():
        """终端页 WS 掉线探测端点: 未认证返回 authenticated=false (需豁免守卫)"""
        return jsonify({'authenticated': isAuthenticated()})

    @app.before_request
    def authGuard():
        # 受控内部联邦身份: 进程内随机密钥命中才放行, 且只开放任务面
        # GET/POST (最小权限); 密钥不对视同没带, 落到下方正常鉴权。
        internal = request.headers.get(INTERNAL_FEDERATION_HEADER) or ''
        if internal and hmac.compare_digest(
                internal, _INTERNAL_FEDERATION_SECRET):
            if not ((request.method in ('GET', 'POST') and (
                    request.path == '/api/tasks'
                    or request.path.startswith('/api/tasks/')))
                    or (request.method == 'GET' and request.path in (
                        '/api/files', '/api/files/read', '/api/files/search',
                        '/api/files/download', '/api/files/thumb'))):
                return jsonify(
                    {'error': '内部联邦身份只开放 /api/tasks* GET/POST'}), 403
            from modules.agent_api import federationTokenName
            g.agentTokenName = federationTokenName()
            g.agentOnBehalfOf = ''
            g.agentLead = ''
            return None
        # 联邦模式: 门面 Deskport 持有本机 token, header 认证免疫 CSRF
        fedToken = config.getFederationToken()
        ticket = request.headers.get('X-Deskport-Ticket')
        if ticket:
            return _ticketGuard(ticket)
        givenToken = request.headers.get('X-Deskport-Token') or ''
        if fedToken and hmac.compare_digest(givenToken.encode(),
                                            fedToken.encode()):
            # 联邦身份同样进审计留痕（批次 FD）: /api/tasks*、/api/worklines*
            # 的 owner 与 agent.task.* 审计记「联邦:<来源>」而非「面板」
            from modules.agent_api import federationTokenName
            g.agentTokenName = federationTokenName()
            g.agentOnBehalfOf = ''
            # 批次 Q：联邦身份不参与指挥链，没有主管
            g.agentLead = ''
            return None
        if isAuthenticated():
            return None
        path = request.path
        # 公告专用令牌最小权限: 只放行 POST /api/agent/announce, 其余 403
        if config.getAnnounceToken() and (request.headers.get('X-Agent-Token') or request.headers.get('Authorization')):
            from modules import agent_api as _annModule
            _a = _annModule.agentFromRequest()
            if _a and _a.get('kind') == 'announce' and not (request.method == 'POST' and path == '/api/agent/announce'):
                return jsonify({'error': '公告专用令牌只允许发系统公告'}), 403
        if any(path == p or path.startswith(p + '/') or path.startswith(p + '?')
               for p in EXEMPT_PREFIXES):
            return None
        # 公开整包命名空间: /api/agent/*.zip 无令牌可达, 存不存在由路由回答
        # （现在只有 /api/agent/skill.zip, 别的名字 404; 需令牌的 pack.zip
        # 有自己的 requireAgentScope, 不受这条影响）
        if path.startswith('/api/agent/') and path.endswith('.zip'):
            return None
        if request.headers.get('Upgrade', '').lower() == 'websocket':
            return 'Unauthorized', 401
        # 智能体反馈通道（批次 F1）：持任何有效令牌（含设备/联邦令牌）可提反馈、
        # 读自己的、追问/确认/重开自己的；身份按令牌名留痕，on_behalf_of 与主管
        # 归属随 g 带进 submitter（调研 S5：归属信息不再丢失）。
        # 检索/状态回写/统计/删除仍是主人会话独有——处理智能体的 feedback:triage
        # 能力与事件流长轮询在 F3，本批不放行。
        if path.startswith('/api/feedback') and _feedbackTokenAllowed(path, request.method):
            from modules import agent_api as agentModule
            agent = agentModule.agentFromRequest()
            if agent is not None:
                g.agentTokenName = agent.get('name') or ''
                g.agentOnBehalfOf = str(agent.get('onBehalfOf') or '')
                g.agentLead = str(agent.get('lead') or '')
                if g.agentLead:
                    leads_store.touch(g.agentLead)
                return None
            # 没令牌 → 落到下方 /api/ 统一 401（与网页未登录一致）
        # 批次 G3：项目登记对智能体令牌开只读（GET /api/settings/projects）——
        # wi new 的 --project 帮助一直指向这个端点，令牌打过去却是 401，主管
        # 只能盲猜项目 id（2026-11-17 拔尖人才反馈）。
        # 批次 REMOTE+（2026-11-18 主人拍板）：全权令牌进一步放开**建/改/删**项目
        # ——主管要能自己登记远端仓库（talent 反馈 a779181c：平台不支持远端
        # 项目时主管只能违规直跑）。upload 等受限令牌依旧只读放行。
        if (path == '/api/settings/projects'
                or path.startswith('/api/settings/projects/')) and request.method in (
                'GET', 'POST', 'DELETE'):
            from modules import agent_api as agentModule
            agent = agentModule.agentFromRequest()
            if agent is not None:
                # GET 只读: 任何有效令牌放行 (与上方注释一致, Gemini P1-1
                # 曾强制 SCOPE_FULL 与注释矛盾); 建/改/删仍全权令牌
                if request.method != 'GET':
                    denied = agentModule.scopeDenied(
                        agent, agentModule.SCOPE_FULL)
                    if denied is not None:
                        return denied
                g.agentTokenName = agent.get('name') or ''
                g.agentOnBehalfOf = str(agent.get('onBehalfOf') or '')
                g.agentLead = str(agent.get('lead') or '')
                if g.agentLead:
                    leads_store.touch(g.agentLead)
                return None
            # 没令牌 → 落到下方 /api/ 统一 401（与网页未登录一致）
        if path.startswith('/api/agent/') or path.startswith('/api/tasks') \
                or path.startswith('/api/worklines') \
                or path.startswith('/api/workitems') \
                or path.startswith('/api/device/') \
                or path.startswith('/api/capability/'):
            # 智能体令牌通道: 无 Cookie 登录时, 长效令牌可放行。
            # /api/tasks、/api/worklines 放行后外部智能体可建任务/收事件/回权限
            # /api/workitems 同档（批次 G2：主管派/看/决策工作项）
            # /api/capability/me 是只读自述(主体+规则+示例判定), 任何有效令牌
            # (含设备令牌) 都该能问"我能干什么", 所以不跟着要 full scope
            from modules import agent_api as agentModule
            agent = agentModule.agentFromRequest()
            if agent is not None:
                if path.startswith('/api/tasks') or path.startswith('/api/worklines') \
                        or path.startswith('/api/workitems'):
                    # 这几组前缀没有逐端点守卫, 在入口统一要求全权 scope
                    # （受限令牌如手机上传 scope 在这里 403, 不进任务端点）
                    denied = agentModule.scopeDenied(agent, agentModule.SCOPE_FULL)
                    if denied is not None:
                        return denied
                g.agentTokenName = agent.get('name') or ''
                # 批次 H：令牌可绑定「代表谁」，写操作审计随事件落下
                g.agentOnBehalfOf = str(agent.get('onBehalfOf') or '')
                # 批次 Q：令牌可绑主管——建任务记 task.lead、按主管筛任务、
                # /api/agent/lead 自查都读它；没绑为 ''（网页会话同样不设）
                g.agentLead = str(agent.get('lead') or '')
                if g.agentLead:
                    # 主管最近活跃（Q7）：同一主管 60 秒内最多写盘一次
                    leads_store.touch(g.agentLead)
                return None
            if path.startswith('/api/agent/') or path.startswith('/api/device/'):
                # /api/device/* 设备收件箱/更新清单: 令牌通道同 agent 面,
                # 会话/全权/设备三档的逐端点判定在 modules/device_inbox.py
                return jsonify({'error': 'unauthorized (需要 X-Agent-Token)'}), 401
            # /api/tasks 未命中令牌 → 落到下方统一 401
        # 执行点设置面：规格允许网页会话/全权令牌；受限令牌仍 403。
        # 其余 /api/settings/* 管理面继续只认网页会话。
        if (path == '/api/settings/agent-nodes'
                or path.startswith('/api/settings/agent-nodes/')):
            from modules import agent_api as agentModule
            agent = agentModule.agentFromRequest()
            if agent is not None:
                denied = agentModule.scopeDenied(agent, agentModule.SCOPE_FULL)
                if denied is not None:
                    return denied
                g.agentTokenName = agent.get('name') or ''
                g.agentOnBehalfOf = str(agent.get('onBehalfOf') or '')
                g.agentLead = str(agent.get('lead') or '')
                if g.agentLead:
                    leads_store.touch(g.agentLead)
                return None
        # 批次 G1：任务会话令牌（X-Deskport-Session-Token）只放行结果提交两处
        # ——/api/mcp 与 /api/tasks/<id>/result；令牌与任务的绑定在端点再校验
        if path.startswith('/api/mcp') or (path.startswith('/api/tasks/')
                                           and path.endswith('/result')):
            from modules import task_result_mcp
            token = request.headers.get(task_result_mcp.TOKEN_HEADER) or ''
            taskId = task_result_mcp.tokenTask(token)
            if taskId and (path.startswith('/api/mcp')
                           or path == '/api/tasks/%s/result' % taskId):
                g.taskResultToken = token
                return None
        if path.startswith('/api/'):
            return jsonify({'error': 'unauthorized'}), 401
        from modules import plugins as pluginModule
        if pluginModule.isPluginApiPath(path):
            return jsonify({'error': 'unauthorized'}), 401
        from modules import external_proxy as externalProxyModule
        if externalProxyModule.isApiPath(path):
            return jsonify({'error': 'unauthorized'}), 401
        nextPath = path
        if request.query_string:
            nextPath += '?' + request.query_string.decode('utf-8', 'replace')
        return redirect('/login?next=' + nextPath)
