# -*- coding: utf-8 -*-
"""系统公告机制（批次 BD）：上线预告 / 完成通知 + 设置页主管收件箱读取。

背景（用户原话：「停水停电不得通知一下别人吗？你这他正在用的的东西你要重启呀。」）：
上线排空会踢掉所有正在跑的任务——预告与完成通知是义务，不是人情。

端点一：POST /api/agent/announce——双通道（照 leads human 条目先例）：
智能体令牌（全权 scope，部署脚本与主控用）+ 网页会话（用户用）。给所有
active lead（status=active）append(leadId, 'up', 'announce', text)——停用/
暂停的不发（排空对她们无影响）；announce 进 URGENT_KINDS（leads_inbox），
托管主管立即唤醒、外部主管下次长轮询看到。频控每令牌每分钟 5 条（公告低频，
防手滑连发），计数落状态目录小 JSON 重启不清零（照 agent_peer 的模式）。
审计 lead.announce（发送方、条数、level）。

端点二：GET /api/settings/leads/<lid>/inbox——设置页主管收件箱（管理面同
鉴权档：只认网页会话，设备/智能体令牌打这些管理接口一律 401，authGuard
自动做到）。只读返 up 条目；令牌通道读收件箱走 /api/agent/leads/inbox
（按令牌绑定的主管）。announce 在设置页带「系统公告」徽标、无回复入口——
公告不是待办，command_view 的 pending 聚合也显式排除它。
"""
import json
import threading
import time

from flask import Blueprint, jsonify, request

from modules import agent_api, events, leads_inbox, leads_store

blueprint = Blueprint('leads_announce', __name__)

MAX_TEXT = 300                # 与 leads_inbox 的 MAX_TEXT 对齐（服务端裁剪）
LEVELS = ('info', 'warn')     # 公告级别：info=常规通告 / warn=预告（重启等）
DEFAULT_LEVEL = 'info'
MAX_TTL_SEC = 7 * 24 * 3600   # ttlSec 上限一周（收件箱无过期机制，只作记录）
RATE_PER_MIN = 5              # 每令牌每分钟公告条数（防手滑连发）
WEB_SENDER = '网页会话'        # 网页会话通道的发送方名（审计留痕）

_LOCK = threading.Lock()


def _ratePath():
    import config
    return config.statePath('announce-rate.json')


def _rateSave(data):
    from modules import state
    state.atomicWriteJson(_ratePath(), data)


def _rateOk(key):
    """频控：返回 (ok, retryAfter 秒)。计数落状态目录，重启不清零。"""
    now = time.time()
    with _LOCK:
        try:
            with open(_ratePath(), encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        hits = [t for t in (data.get(key) or [])
                if isinstance(t, (int, float)) and now - t < 60]
        if len(hits) >= RATE_PER_MIN:
            data[key] = hits
            _rateSave(data)
            return False, int(60 - (now - hits[0])) + 1
        hits.append(now)
        data[key] = hits
        _rateSave(data)
        return True, 0


def _parseBody():
    """请求体校验：text 必填（≤MAX_TEXT，服务端裁剪）；level ∈ info/warn
    （缺省 info）；ttlSec 可选（0–一周的整数秒，只记进 ref——收件箱没有
    过期机制，不假装有）。"""
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        return None, (jsonify({'error': '请求体必须是 JSON 对象'}), 400)
    text = str(data.get('text') or '').strip()
    if not text:
        return None, (jsonify({'error': 'text 不能为空'}), 400)
    level = str(data.get('level') or DEFAULT_LEVEL).strip() or DEFAULT_LEVEL
    if level not in LEVELS:
        return None, (jsonify({'error': 'level 只支持 %s'
                               % ' / '.join(LEVELS)}), 400)
    ttlSec = data.get('ttlSec')
    if ttlSec is not None:
        bad = isinstance(ttlSec, bool) or not isinstance(ttlSec, (int, float)) \
            or ttlSec != int(ttlSec) or ttlSec < 0 or ttlSec > MAX_TTL_SEC
        if bad:
            return None, (jsonify({'error': 'ttlSec 必须是 0–%d 的整数秒'
                                   % MAX_TTL_SEC}), 400)
        ttlSec = int(ttlSec)
    return {'text': text[:MAX_TEXT], 'level': level, 'ttlSec': ttlSec}, None


def _senderName(agent):
    """发送方名（审计用）：令牌名 / 联邦来源 / 网页会话。"""
    if agent is not None:
        return str(agent.get('name') or '') or '智能体令牌'
    return WEB_SENDER


def _broadcast(text, level, ttlSec):
    """给所有 active 主管各落一条 announce；返回落箱明细（list）。

    停用/暂停的不发（排空对她们无影响）。hosted 立即唤醒（wakeNow 内部
    只唤醒 hosted，external 自然跳过——条目落箱，对方下次长轮询看到）。
    """
    sent = []
    for lead in leads_store.list():
        if not isinstance(lead, dict) or str(lead.get('status') or '') != 'active':
            continue
        leadId = str(lead.get('id') or '')
        if not leadId:
            continue
        ref = {'level': level}
        if ttlSec is not None:
            ref['ttlSec'] = ttlSec
        seq = leads_inbox.append(leadId, 'up', 'announce', text, ref)
        if seq:
            leads_inbox.wakeNow(leadId)
            sent.append({'leadId': leadId,
                         'name': str(lead.get('name') or ''), 'seq': seq})
    return sent


@blueprint.route('/api/agent/announce', methods=['POST'])
def agentAnnounce():
    """系统公告（批次 BD）：给所有 active 主管广播一条通告。

    双通道：带令牌走全权 scope 校验（部署脚本与主控用——非全权 403；未认证
    401 由 authGuard 在入口拦）；网页会话直接放行（用户用）。频控每令牌
    每分钟 RATE_PER_MIN 条（网页会话通道按固定键计数）。审计 lead.announce。
    """
    agent = agent_api.agentFromRequest()
    if agent is not None and not (agent_api.agentHasScope(agent, agent_api.SCOPE_FULL)
                                  or agent_api.agentHasScope(agent, agent_api.SCOPE_ANNOUNCE)):
        return agent_api.scopeDenied(agent, agent_api.SCOPE_ANNOUNCE)
    body, err = _parseBody()
    if err:
        return err
    rateKey = str(agent.get('name') or '') if agent is not None else WEB_SENDER
    ok, retryAfter = _rateOk(rateKey)
    if not ok:
        return jsonify({'error': '公告太频繁（每令牌每分钟 %d 条），%d 秒后重试'
                       % (RATE_PER_MIN, retryAfter),
                        'retryAfter': retryAfter}), 429
    sent = _broadcast(body['text'], body['level'], body['ttlSec'])
    events.log('lead.announce', _senderName(agent), 'ok',
               'count=%d level=%s' % (len(sent), body['level']),
               request.remote_addr)
    return jsonify({'ok': True, 'count': len(sent), 'level': body['level'],
                    'sent': sent})


@blueprint.route('/api/settings/leads/<lid>/inbox')
def settingsLeadInbox(lid):
    """设置页主管收件箱（批次 BD）：网页会话读该主管的 up 条目（只读）。

    管理面同鉴权档（/api/settings/leads* 只认网页会话）；令牌通道读收件箱
    走 /api/agent/leads/inbox（按令牌绑定的主管）。after 缺省 0（增量读），
    条目照返——announce 由前端带「系统公告」徽标。正文不可信：响应带引用
    红线（与令牌通道同字段）。
    """
    lead = leads_store.get(lid)
    if lead is None:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    try:
        after = int(request.args.get('after') or 0)
    except ValueError:
        after = 0
    entries, lastSeq = leads_inbox.entriesAfter(lid, after, 'up')
    return jsonify({'entries': entries, 'lastSeq': lastSeq,
                    'lead': {'id': str(lead.get('id') or ''),
                             'name': str(lead.get('name') or '')},
                    'note': leads_inbox.QUOTE_NOTE})
