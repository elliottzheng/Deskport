# -*- coding: utf-8 -*-
"""原生 inbox 事件长轮询（Dot CLI 改进②）：GET /api/agent/leads/inbox/wait。

与既有 GET /api/agent/leads/inbox?after=&wait= 同一存储、同一游标语义，
差别在事件形状：每条事件带幂等 event_id（= "<leadId>:<seq>"，seq 每
主管单调递增且截头不复用，同一条目无论长轮询重读、webhook 重试还是
服务重启后重读，event_id 恒定——消费方按 event_id 去重即可安全重放）。
webhook payload 同步带同一 event_id（modules/lead_webhook），两条通道
对同一条目给出同一个 id，混合消费不重复处理。

参数：since=<seq> 游标（缺省 0；after 为同义旧名）、timeout=<秒> 长等
（1–600，缺省 30；wait 为同义旧名；0 = 立即返回）。到期无新事件不是
错误：200 + events=[] + timedOut=true，游标原样返回，拿 cursor 继续等。
响应：{events:[{event_id,eventId,seq,kind,at,text,ref,attachments?,
resolved}], cursor, lastSeq, timedOut, lead, note}。cursor = 本批最大
seq（无事件时为 since），下次 since=cursor 即不重不漏。正文不可信，
响应带引用红线（与 inbox 读接口一致）。
"""
import time

from flask import Blueprint, g, jsonify, request

from modules import agent_api, events, leads_inbox, leads_store

blueprint = Blueprint('inbox_events', __name__)
POLL_SEC = 0.5
DEFAULT_TIMEOUT_SEC = 30


def eventIdOf(leadId, entry):
    """幂等事件 id：条目落箱时已写入 eventId，旧条目按 leadId:seq 现算。"""
    return str((entry or {}).get('eventId')
               or '%s:%s' % (leadId, (entry or {}).get('seq') or 0))


def eventOf(leadId, entry, lead=None):
    event = dict(entry)
    event['event_id'] = event['eventId'] = eventIdOf(leadId, entry)
    if lead is not None:
        event['resolved'] = leads_inbox.entryResolved(lead, entry)
    return event


def _boundLead():
    """全权 + kind 白名单 + 主管 active 三重门（Neon P0-1，对齐
    agent_peer._guard / lead_webhook._boundLead）：受限令牌（upload/
    share 带 lead）/设备/联邦/票据一律 403，paused/retired 主管 403，
    未绑定 400。"""
    agent, err = agent_api.requireAgentScope(agent_api.SCOPE_FULL)
    if err:
        return None, err
    if str(agent.get('kind') or '') not in ('', 'agent'):
        events.log('inbox.wait.deny', str(agent.get('name') or ''), 'deny',
                   'kind=%s' % agent.get('kind'), request.remote_addr)
        return None, (jsonify({'error': '只有智能体令牌能读收件箱事件',
                               'code': 'kind_forbidden'}), 403)
    leadId = str(agent.get('lead') or getattr(g, 'agentLead', '') or '')
    lead = leads_store.get(leadId) if leadId else None
    if not isinstance(lead, dict):
        return None, (jsonify({'error': '当前令牌未绑定主管；先用 '
                                         '/api/settings/leads 建主管并绑令牌',
                               'code': 'lead_not_bound'}), 400)
    if (lead.get('status') or '') != 'active':
        return None, (jsonify({'error': '绑定主管非 active 状态',
                               'code': 'lead_not_active'}), 403)
    return lead, None


def _intArg(*names):
    for name in names:
        raw = request.args.get(name)
        if raw not in (None, ''):
            try:
                return int(raw)
            except ValueError:
                return 0
    return 0


@blueprint.route('/api/agent/leads/inbox/wait')
def agentInboxWait():
    lead, err = _boundLead()
    if err:
        return err
    since = max(_intArg('since', 'after'), 0)
    rawTimeout = request.args.get('timeout')
    if rawTimeout in (None, ''):
        rawTimeout = request.args.get('wait')
    if rawTimeout in (None, ''):
        timeoutSec = DEFAULT_TIMEOUT_SEC
    else:
        from modules.task_wait import parseWaitSeconds
        timeoutSec = parseWaitSeconds(rawTimeout) or 0
    deadline = time.monotonic() + timeoutSec if timeoutSec else None
    entries, lastSeq = leads_inbox.entriesAfter(lead['id'], since, 'up')
    if not entries and deadline is not None \
            and time.monotonic() < deadline:
        from modules.task_wait import releaseLongWait, tryAcquireLongWait
        if not tryAcquireLongWait():    # 长等并发满（Neon P1-2）
            return jsonify({'error': '长轮询并发已满，稍后重试',
                            'code': 'long_wait_busy'}), 503
        try:
            while not entries and time.monotonic() < deadline:
                time.sleep(POLL_SEC)
                entries, lastSeq = leads_inbox.entriesAfter(
                    lead['id'], since, 'up')
        finally:
            releaseLongWait()
    evts = [eventOf(lead['id'], e, lead) for e in entries]
    cursor = max((int(e.get('seq') or 0) for e in entries), default=since)
    return jsonify({'events': evts, 'cursor': cursor, 'lastSeq': lastSeq,
                    'timedOut': not evts and bool(timeoutSec),
                    'lead': {'id': lead.get('id') or '',
                             'name': lead.get('name') or ''},
                    'note': leads_inbox.QUOTE_NOTE})
