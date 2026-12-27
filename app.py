# -*- coding: utf-8 -*-
"""Web 管理平台 — 入口。端口 6789, 页面与 API 均受登录守卫保护。

`create_app()` 负责装配；模块级 `app` 仅为兼容既有入口与测试。
"""
import gzip
import html
import json
import logging
import mimetypes
import os
import sys
from urllib.parse import urlencode

from flask import (Blueprint, Flask, Response, abort, redirect, request,
                   send_from_directory)
from flask_sock import Sock

import auth
import config

from modules import meta as metaModule  # noqa: E402
from modules import system as systemModule  # noqa: E402
from modules import state_owner as stateOwnerModule  # noqa: E402  L6：状态目录所有者锁
from modules import task_health as taskHealthModule  # noqa: E402  批次 L：重启续接 + 卡住巡检
from modules import files as filesModule  # noqa: E402
from modules import command as commandModule  # noqa: E402
from modules import screen as screenModule  # noqa: E402
from modules import aihandoff as aiModule  # noqa: E402
from modules import control as controlModule  # noqa: E402
from modules import settings as settingsModule  # noqa: E402
from modules import capability_api as capabilityApiModule  # noqa: E402
from modules import agent_tokens as agentTokensModule  # noqa: E402
from modules import leads_api as leadsApiModule  # noqa: E402
from modules import agent_peer as agentPeerModule  # noqa: E402  批次 PM：平级消息与登记薄
from modules import cli_login as cliLoginModule, leads_announce as leadsAnnounceModule  # noqa: E402  批次 BD：系统公告（上线预告/完成通知）+ 设置页主管收件箱读取
from modules import leads_hosted as leadsHostedModule  # noqa: E402
from modules import leads_inbox as leadsInboxModule  # noqa: E402
from modules import lead_webhook as leadWebhookModule, inbox_events as inboxEventsModule  # noqa: E402  webhook 回调 + inbox 事件长轮询
from modules import ssh as sshModule  # noqa: E402
from modules import tasks as tasksModule  # noqa: E402
from modules import terminal as terminalModule  # noqa: E402
from modules import plugins as pluginsModule  # noqa: E402
from modules import agent_api as agentApiModule, agent_exec_jobs as agentExecJobsModule  # noqa: E402  exec job 路由挂 agent 蓝图
from modules import agent_sessions as agentSessionsModule  # noqa: E402
from modules import agent_sftp as agentSftpModule  # noqa: E402
from modules import agent_sftp_write as agentSftpWriteModule  # noqa: E402  路由注册
from modules import agent_local as agentLocalModule  # noqa: E402
from modules import agent_upload as agentUploadModule  # noqa: E402
from modules import agent_share as agentShareModule  # noqa: E402  路由注册
from modules import share_web as shareWebModule  # noqa: E402  路由注册
from modules import agent_skill_files as agentSkillFilesModule  # noqa: E402  路由注册
from modules import agent_skills as agentSkillsModule  # noqa: E402  路由注册
from modules import agent_handbook as agentHandbookModule  # noqa: E402  路由注册
from modules import agent_tools as agentToolsModule  # noqa: E402  路由注册
from modules import feedback as feedbackModule  # noqa: E402
from modules import device_auth as deviceAuthModule  # noqa: E402  路由注册
from modules import device_pair as devicePairModule  # noqa: E402  扫码配对路由注册
from modules import device_inbox as deviceInboxModule  # noqa: E402  设备收件箱+APK更新清单路由注册
from modules import agent_nodes as agentNodesModule  # noqa: E402
from modules import command_view as commandViewModule  # noqa: E402  指挥台聚合视图（批次 U）
from modules import tasks_federation as tasksFederationModule  # noqa: E402  路由注册
from modules import tasks_rename as tasksRenameModule  # noqa: E402  路由注册（PATCH 改名，批次 T）
from modules import task_archive_api as taskArchiveApiModule, task_p2_api as taskP2ApiModule  # noqa: E402  P1/P2
from modules import task_kimi_sessions as taskKimiSessionsModule  # noqa: E402  路由注册（接手候选，批 G1 拆出）
from modules import task_result_api as taskResultApiModule  # noqa: E402  路由注册（结构化结果 HTTP，批 G1）
from modules import workitem_recover as workitemRecoverModule  # noqa: E402  批次 G2：重启恢复
from modules import workitem_watch as workitemWatchModule  # noqa: E402  批次 G2：流水线巡检（起不来/卡死/提前收工）
from modules import workitem_api as workitemApiModule  # noqa: E402  路由注册（/api/workitems，批 G2）
from modules import task_result_mcp as taskResultMcpModule  # noqa: E402  路由注册（submit_result MCP，批 G1）
from modules import worklines_api as worklinesModule  # noqa: E402  路由注册
from modules import external_proxy as externalProxyModule  # noqa: E402
from modules.federation import core as federationModule  # noqa: E402
from modules import files_federation as filesFederationModule  # noqa: E402
from modules.federation import update as fedUpdateModule  # noqa: E402  联邦更新分发
from modules import fleet as fleetModule  # noqa: E402  机群观测
from modules import files_relay as filesRelayModule  # noqa: E402  发送到联邦

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(BASE_DIR, 'frontend')


def _setupLogging():
    """会话生命周期日志 (spawn/reap/exit) 落到 run.log, 便于事后定位。
    只接管本项目模块, 不碰 werkzeug 的访问日志, 避免重复行。"""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s [%(name)s] %(message)s', '%Y-%m-%d %H:%M:%S'))
    for name in ('app', 'termcore', 'localterm', 'ssh', 'files', 'sessionproxy',
                 'control', 'plugins', 'external_proxy', 'federation'):
        logger = logging.getLogger(name)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False


_setupLogging()

pages = Blueprint('pages', __name__)

# /app 是唯一壳入口；旧深链保留给 ?embed=1 (壳内 iframe) 与兼容跳转
PAGES = {
    '/app': 'app.html',
    '/tasks': 'tasks.html',
    '/m/share': 'm-share.html',      # 手机分享表单（暂存 ticket + Cookie 会话）
}

LEGACY_PAGES = {
    '/': ('index.html', None),
    '/terminal': ('terminal.html', {'view': 'session', 'kind': 'local'}),
    '/ssh': ('ssh.html', {'view': 'session', 'kind': 'ssh'}),
    '/files': ('files.html', {'view': 'files'}),
    '/screen': ('screen.html', {'view': 'screen'}),
    '/command': ('command.html', {'view': 'command'}),
    '/fleet': ('fleet.html', {'view': 'fleet'}),      # 机群观测（hub 单向拉取）
    '/settings': ('settings.html', {'view': 'settings'}),
}


@pages.route('/inbox')
def inboxLocation():
    """收件箱已并入文件页, 作为虚拟位置; 统一回到壳内文件视图。"""
    return redirect('/app?view=files&loc=inbox', code=302)


def _makePageHandler(filename):
    def handler():
        # 页面里的 __BUILD__ 占位替换为当前构建号, 静态资源带上缓存戳
        path = os.path.join(FRONTEND_DIR, filename)
        try:
            with open(path, 'r', encoding='utf-8') as f:
                page = f.read().replace('__BUILD__', metaModule.BUILD)
        except OSError:
            return send_from_directory(FRONTEND_DIR, filename)
        brand = html.escape(config.getBrandName())
        page = page.replace('Deskport', brand)
        navJson = json.dumps(pluginsModule.getNavItems() + externalProxyModule.getNavItems()
                             + federationModule.externalNavItems(),
                             ensure_ascii=False).replace('<', '\\u003c')
        headInject = ('<head>\n<meta name="wp-brand" content="%s">'
                      '\n<script>window.__WP_PLUGIN_NAV__=%s;</script>' % (brand, navJson))
        page = page.replace('<head>', headInject, 1)
        resp = Response(page, mimetype='text/html')
        resp.headers['Cache-Control'] = 'no-cache'
        return resp
    handler.__name__ = 'page_' + filename.replace('.', '_')
    return handler


def _makeLegacyHandler(filename, target):
    page = _makePageHandler(filename)

    def handler():
        # 壳内 iframe 直接取旧页面，绝不能再次重定向
        if request.args.get('embed') == '1':
            return page()
        if not target:
            return redirect('/app', code=302)
        params = request.args.to_dict(flat=True)
        params.pop('embed', None)
        params.update(target)
        return redirect('/app?' + urlencode(params), code=302)
    handler.__name__ = 'legacy_' + filename.replace('.', '_')
    return handler


@pages.route('/assets/<path:filename>')
def assets(filename):
    ext = os.path.splitext(filename)[1].lower()
    if ext in ('.css', '.js', '.svg', '.json', '.webmanifest'):
        # 文本资源读入内存，交给 gzipText 压缩；send_from_directory 的
        # direct_passthrough 会绕过 after_request，导致 JS/CSS 无法 gzip
        path = os.path.join(FRONTEND_DIR, 'assets', filename)
        if not os.path.isfile(path):
            abort(404)
        mimetype = mimetypes.guess_type(path)[0] or 'application/octet-stream'
        with open(path, 'rb') as f:
            resp = Response(f.read(), mimetype=mimetype)
    else:
        resp = send_from_directory(os.path.join(FRONTEND_DIR, 'assets'), filename,
                                   conditional=True)
    if request.args.get('v'):
        resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    else:
        resp.headers['Cache-Control'] = 'no-cache'
    return resp


@pages.route('/manifest.webmanifest')
def manifest():
    """PWA 清单：让手机把 /app 装成独立应用(standalone)，名称跟随品牌设置。"""
    path = os.path.join(FRONTEND_DIR, 'manifest.webmanifest')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {'name': 'Deskport', 'short_name': 'Deskport', 'start_url': '/app',
                'display': 'standalone', 'icons': []}
    brand = config.getBrandName()
    data['name'] = brand
    data['short_name'] = brand[:12]
    resp = Response(json.dumps(data, ensure_ascii=False),
                    mimetype='application/manifest+json')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@pages.route('/sw.js')
def serviceWorker():
    """Service Worker 必须从根路径提供, 才能拿到 scope=/。"""
    resp = send_from_directory(FRONTEND_DIR, 'sw.js', mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp


def gzipText(resp):
    """文本资源 gzip：Vue 158KB / xterm 284KB 原样传输在手机远控下很慢。
    跳过流式响应(MJPEG)、已编码、非文本与 <1KB 的响应。"""
    try:
        if resp.direct_passthrough or resp.is_streamed or resp.status_code != 200:
            return resp
        if resp.headers.get('Content-Encoding'):
            return resp
        if 'gzip' not in (request.headers.get('Accept-Encoding') or '').lower():
            return resp
        mimetype = (resp.mimetype or '').lower()
        if mimetype not in ('text/html', 'text/css', 'text/plain', 'text/javascript',
                            'application/javascript', 'application/json',
                            'application/manifest+json', 'image/svg+xml', 'text/xml'):
            return resp
        data = resp.get_data()
        if len(data) < 1024:
            return resp
        resp.set_data(gzip.compress(data, 6))
        resp.headers['Content-Encoding'] = 'gzip'
        resp.headers['Vary'] = 'Accept-Encoding'
    except (RuntimeError, OSError, ValueError):
        pass
    return resp


def skillVersionHeaders(resp):
    """技能包版本协商（2026-11-14 用户提议）：智能体面每个响应都带线上版本号，
    客户端（driver.py/deskport.py）在请求头上报自己 SKILL.md 里的「技能版本」——
    对不上就再附一个 stale 标记。更新频繁的节奏下，旧脚本不用等撞上 breaking
    change（如 engine 字段移除）才知道自己落后，driver 在每轮 DONE 行提醒重拉
    skill.zip。不带版本的客户端（更老的脚本）只收版本号，不被打标。"""
    path = request.path or ''
    if not (path.startswith('/api/agent/') or path.startswith('/api/tasks')
            or path.startswith('/api/worklines') or path.startswith('/api/capability/')):
        return resp
    from modules.agent_skill_files import skillVersion
    current = skillVersion('deskport')
    resp.headers['X-Deskport-Skill-Version'] = current
    local = (request.headers.get('X-Deskport-Skill-Version') or '').strip()
    if local and local != current:
        resp.headers['X-Deskport-Skill-Stale'] = '1'
    return resp


# 显式注册表：蓝图模块与 register(app) 模块分开，新增模块必须在这里登记。
BLUEPRINT_MODULES = (filesModule, commandModule, screenModule, aiModule,
                     controlModule, tasksModule, settingsModule,
                     capabilityApiModule,
                     agentTokensModule, leadsApiModule, leadsHostedModule,
                    leadsInboxModule,
                     pluginsModule, agentApiModule, agentHandbookModule,
                     agentToolsModule,
                     agentNodesModule,
                     commandViewModule,
                     tasksFederationModule, worklinesModule, feedbackModule,
                     tasksRenameModule, taskArchiveApiModule, taskP2ApiModule,
                     taskKimiSessionsModule, taskResultApiModule,
                     taskResultMcpModule, workitemApiModule,
                     agentPeerModule, leadsAnnounceModule, cliLoginModule,
                     leadWebhookModule, inboxEventsModule)
# agent_sessions / agent_sftp / agent_upload / agent_share / share_web / agent_skill_files / agent_exec_jobs 与 agent_api 共用同一蓝图对象：
# 上面的 import 已把路由挂到该蓝图，随 agentApiModule 一次注册，无需重复登记。
REGISTER_MODULES = (systemModule, metaModule, tasksModule,
                    worklinesModule, filesFederationModule, fedUpdateModule,
                    fleetModule, filesRelayModule)


def _registerModules(app, sock, pluginRoots=None, pluginNavDir=None):
    for module in REGISTER_MODULES:
        module.register(app)
    for module in BLUEPRINT_MODULES:
        app.register_blueprint(module.blueprint)

    # 会话托管: 本机终端与远程 SSH 各自一个守护进程, 按配置分别代理
    # 会话只在守护进程里跑：不再按"配不配 sessiondUrl"二选一——那条兜底
    # 会让升级重启连带杀掉全部本地会话（2026-11-17 事故）。守护进程不在时
    # 这里就是 502，不再静默退化成进程内会话。
    sshModule.register(app, sock, sessionRoutes=False)
    terminalModule.register(app, sock, sessionRoutes=False)
    from modules import sessionproxy
    sessionproxy.register(app, sock)
    logging.getLogger('app').info(
        'sessiond local=%s ssh=%s', config.getSessiondUrl('local'),
        config.getSessiondUrl('ssh'))

    # 插件最后加载：legacy 插件注册根路径，冲突时宿主路由优先
    pluginsModule.load(app, roots=pluginRoots, navDir=pluginNavDir)

    # 外部应用反代挂载: prefix 与已注册路由重合时 validatePrefix 抛错, 装配失败;
    # 空配置也要走 register 清空登记, 保证多次 create_app 互不残留
    externalProxyModule.register(app, config.getExternalApps())

    # 联邦: 刷新线程据此把远端广播、且 remotes[].apps 白名单允许的应用挂进来
    federationModule.bindApp(app, sock)

    # 主管收件箱: sweeper 据此唤醒托管主管（合并窗口内的未投递条目）并发无动静提示
    leadsInboxModule.bindApp(app)

    # 批次 L 任务巡检: 重启 60s 后自动续接（L3）+ 工具卡住报警（L4）
    taskHealthModule.bindApp(app)

    # 批次 G2 流水线: 重启恢复（幂等重建指针）+ 巡检循环
    workitemRecoverModule.recover()
    workitemWatchModule.bindApp(app)


def _installApiJsonErrors(app):
    """/api/* 的 404/405/500 一律 JSON（外部智能体反馈 §3.8）。

    智能体解析不了 Flask 的 HTML 错误页；500 的 traceback 落日志，
    响应带 requestId 便于关联。
    """
    import traceback
    import uuid
    from flask import jsonify

    def _isApi():
        return (request.path or '').startswith('/api/')

    @app.errorhandler(404)
    def apiNotFound(e):
        if not _isApi():
            return e
        return jsonify({'error': '接口不存在: %s' % request.method + ' '
                        + request.path, 'code': 404}), 404

    @app.errorhandler(405)
    def apiMethodNotAllowed(e):
        if not _isApi():
            return e
        return jsonify({'error': '方法不允许: %s %s' % (request.method, request.path),
                        'code': 405}), 405

    @app.errorhandler(500)
    def apiServerError(e):
        if not _isApi():
            return e
        reqId = uuid.uuid4().hex[:12]
        logging.getLogger('app').error(
            '[%s] 500 at %s %s\n%s', reqId, request.method, request.path,
            traceback.format_exc())
        return jsonify({'error': '服务内部错误（详见服务端日志）',
                        'code': 500, 'requestId': reqId}), 500


def create_app(pluginRoots=None, pluginNavDir=None):
    """装配一个独立 Flask 实例；测试可多次调用，互不共享路由状态。"""
    app = Flask(__name__)
    app.config['SOCK_SERVER_OPTIONS'] = {'max_message_size': 1048576}
    sock = Sock(app)
    # L6：web 启动即取状态目录所有者锁——其它进程（探针脚本/locald/sshd）
    # 再碰 TaskRepository/feedback/leads 等存储时只读；旧进程退出即释放
    stateOwnerModule.acquire()

    auth.register(app)
    _installApiJsonErrors(app)
    app.register_blueprint(pages)
    for route, filename in PAGES.items():
        app.add_url_rule(route, endpoint='page_' + filename.replace('.', '_'),
                         view_func=_makePageHandler(filename), methods=['GET'])
    for route, (filename, target) in LEGACY_PAGES.items():
        app.add_url_rule(route, endpoint='legacy_' + filename.replace('.', '_'),
                         view_func=_makeLegacyHandler(filename, target), methods=['GET'])
    app.after_request(gzipText)
    app.after_request(skillVersionHeaders)

    _registerModules(app, sock, pluginRoots, pluginNavDir)
    sock.init_app(app)
    return app, sock


app, sock = create_app()


if __name__ == '__main__':
    port = config.getPort()
    # Windows: werkzeug 默认 SO_REUSEADDR, 两个实例能静默绑同一端口并随机分配
    # 连接 (表现为同一 URL 时而 200 时而 404)。独占绑定让重复启动显式失败,
    # 由看门狗在端口空闲后拉起, 不产生双实例抢连。
    from werkzeug.serving import BaseWSGIServer
    BaseWSGIServer.allow_reuse_address = False
    # 生产化运行: 无 debug / 无 reloader (后端调研报告建议)
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True)
