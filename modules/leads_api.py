# -*- coding: utf-8 -*-
"""主管管理面（批次 Q P1）与令牌通道。

`/api/settings/leads*` 只认网页会话；`GET /api/agent/lead` 接受任何有效令牌，
`POST /api/agent/lead` 接受全权智能体令牌自助注册并认领历史任务。
绑定存在 `config.agentTokens[].lead`，吊销令牌自然解绑；审计覆盖主管、
令牌绑定、任务绑定、收件箱与自助注册。

批次 A：托管主管停用（retired）/删除即吊销专属令牌，暂停（paused）只拦新派活。
"""
import json
import time

from flask import Blueprint, jsonify, request

import config
from modules import agent_api, events, leads_hosted, leads_inbox, leads_store, tasks_store

blueprint = Blueprint('leads', __name__)

# PATCH 只许改这三个键（status 的合法值在 leads_store.STATUSES）
PATCH_KEYS = ('name', 'project', 'status')
# 自助注册认领窗口（批次 SR 追加）：未结束的任务随便认领，已结束的
# （closed/cancelled）只认最近 7 天内的——更早的改了也没人看，还搅乱
# 历史计数
CLAIM_WINDOW_SEC = 7 * 24 * 3600
ENDED_STATUSES = ('closed', 'cancelled')


def _tokenNames(leadId):
    """绑到该主管的令牌名（按 config 现值算，吊销后自然消失）。"""
    return [str(t.get('name') or '') for t in config.getAgentTokens()
            if str(t.get('lead') or '') == leadId]


def _taskCounts(leadId):
    """该主管名下的任务计数（total/running/waiting）。"""
    tasks_store.repo.load()
    rows = [t for t in tasks_store.repo.list()
            if (t.get('lead') or '') == leadId]
    return {'total': len(rows),
            'running': sum(1 for t in rows if t.get('status') == 'running'),
            'waiting': sum(1 for t in rows if t.get('status') == 'waiting')}


def _secs(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _claimOwnTasks(tokenName, leadId):
    """把这个令牌之前建的、没记归属的任务认领到新主管名下（批次 SR 追加）。

    只认 owner == 令牌名且 lead 为空的任务：未结束的全认，已结束的
    （closed/cancelled）只认最近 7 天内结束的（认领窗口见 CLAIM_WINDOW_SEC）。
    返回认领条数；0 条不写盘。
    """
    claimed = 0
    now = time.time()
    with tasks_store.repo.lock:
        tasks_store.repo.load()
        for task in tasks_store.repo.list():
            if str(task.get('owner') or '') != tokenName \
                    or str(task.get('lead') or ''):
                continue
            if str(task.get('status') or '') in ENDED_STATUSES:
                ended = max(_secs(task.get('lastActiveAt')),
                            _secs(task.get('endedAt')),
                            _secs(task.get('createdAt')))
                if now - ended > CLAIM_WINDOW_SEC:
                    continue
            task['lead'] = leadId
            claimed += 1
        if claimed:
            tasks_store.repo.save()
    return claimed


def _record(lead):
    """管理列表视图：记录 + 绑定的令牌名 + 任务计数。"""
    out = dict(lead)
    out['tokens'] = _tokenNames(str(lead.get('id') or ''))
    out['tasks'] = _taskCounts(str(lead.get('id') or ''))
    return out


def _findToken(tokenId):
    tokens = config.getAgentTokens()
    entry = next((t for t in tokens if str(t.get('id') or '') == str(tokenId)),
                 None)
    return tokens, entry


def _findAgentToken(agent):
    tokens = config.getAgentTokens()
    agentId = str(agent.get('id') or '')
    entry = next((t for t in tokens if agentId
                  and str(t.get('id') or '') == agentId), None)
    if entry is None:
        name = str(agent.get('name') or '')
        entry = next((t for t in tokens if name
                      and str(t.get('name') or '') == name), None)
    return tokens, entry


def _agentLeadBody(lead):
    """令牌通道视图：主管六字段（GET 自查与 POST 注册同一形状）。"""
    return {'id': lead.get('id') or '', 'name': lead.get('name') or '',
            'project': lead.get('project') or '', 'kind': lead.get('kind') or '',
            'parent': lead.get('parent') or '', 'status': lead.get('status') or ''}


@blueprint.route('/api/settings/leads', methods=['GET'])
def listLeads():
    leads = sorted(leads_store.list(), key=lambda l: l.get('createdAt', 0))
    return jsonify({'leads': [_record(lead) for lead in leads]})


@blueprint.route('/api/settings/leads', methods=['POST'])
def createLead():
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    lead, err = leads_store.create(data.get('name'), data.get('project'),
                                   data.get('kind') or 'external')
    if err:
        return jsonify({'error': err}), 400
    events.log('lead.created', lead['name'], 'ok',
               'kind=%s project=%s' % (lead['kind'], lead['project'] or '-'),
               request.remote_addr)
    return jsonify({'lead': lead}), 201


@blueprint.route('/api/settings/leads/<lid>', methods=['PATCH'])
def updateLead(lid):
    lead = leads_store.get(lid)
    if lead is None:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    unknown = [str(k) for k in data if k not in PATCH_KEYS]
    if unknown:
        return jsonify({'error': 'PATCH 只支持 %s，不认: %s'
                       % (' / '.join(PATCH_KEYS), '、'.join(sorted(unknown)))}), 400
    updated, err = leads_store.update(lid, data)
    if err == leads_store.NOT_FOUND:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    if err:
        return jsonify({'error': err}), 400
    # 批次 A：停用（retired）托管主管 = 吊销它的专属令牌（暂停不吊销——
    # 只拦建任务，Q 的语义）。重新 active 不会恢复令牌，用户需重走一键创建
    if 'status' in data \
            and str(data.get('status') or '').strip() == 'retired' \
            and str(updated.get('kind') or '') == 'hosted':
        leads_hosted.revokeLeadTokens(updated)
    events.log('lead.updated', updated['name'], 'ok',
               json.dumps({k: data.get(k) for k in PATCH_KEYS if k in data},
                          ensure_ascii=False)[:200], request.remote_addr)
    return jsonify({'lead': updated})


@blueprint.route('/api/settings/leads/<lid>', methods=['DELETE'])
def deleteLead(lid):
    lead = leads_store.get(lid)
    if lead is None:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    name = lead.get('name') or lid
    # 批次 A：托管主管的令牌是中枢一键签发的专属令牌，生命周期跟着主管走——
    # 删除即吊销，不再走「还绑着令牌 → 409 先解绑」那条（那是手工绑定的语义）
    hosted = str(lead.get('kind') or '') == 'hosted'
    bound = _tokenNames(lid)
    if bound and not hosted:
        # 令牌还绑着：删了记录，这些令牌建任务时会 403 悬空——先解绑
        return jsonify({'error': '主管 %s 还绑着 %d 个令牌（%s）——先解绑，'
                                 '或把 status 改成 retired 停用'
                       % (name, len(bound), '、'.join(bound))}), 409
    counts = _taskCounts(lid)
    if counts['total']:
        # 有任务引用：删了记录，这些任务的归属就说不清了——建议 retired
        return jsonify({'error': '主管 %s 名下有 %d 个任务（%d 个在跑）——'
                                 '先处理掉，或把 status 改成 retired 停用'
                       % (name, counts['total'], counts['running'])}), 409
    if hosted:
        leads_hosted.revokeLeadTokens(lead)
    leads_store.remove(lid)
    events.log('lead.deleted', name, 'ok', '', request.remote_addr)
    return jsonify({'ok': True})


@blueprint.route('/api/settings/leads/<lid>/tokens', methods=['POST'])
def bindToken(lid):
    lead = leads_store.get(lid)
    if lead is None:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    data = request.get_json(force=True, silent=True) or {}
    tokenId = str(data.get('tokenId') or '').strip()
    if not tokenId:
        return jsonify({'error': '缺少 tokenId（要绑到该主管的令牌 id）'}), 400
    tokens, entry = _findToken(tokenId)
    if entry is None:
        return jsonify({'error': '令牌不存在: %s' % tokenId}), 404
    current = str(entry.get('lead') or '')
    if current and current != lid:
        other = leads_store.get(current)
        return jsonify({'error': '该令牌已绑到主管 %s——一个令牌最多绑一个'
                                 '主管，先从那边解绑'
                       % ((other or {}).get('name') or current)}), 409
    entry['lead'] = lid
    config.setAgentTokens(tokens)
    events.log('lead.token.bound', lead.get('name') or lid, 'ok',
               'token=%s' % (entry.get('name') or tokenId), request.remote_addr)
    return jsonify({'lead': lead})


@blueprint.route('/api/settings/leads/<lid>/tokens/<tokenId>',
                 methods=['DELETE'])
def unbindToken(lid, tokenId):
    lead = leads_store.get(lid)
    if lead is None:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    tokens, entry = _findToken(tokenId)
    if entry is None:
        return jsonify({'error': '令牌不存在: %s' % tokenId}), 404
    current = str(entry.get('lead') or '')
    if current and current != lid:
        other = leads_store.get(current)
        return jsonify({'error': '该令牌绑的是主管 %s，不是 %s——要解绑请到'
                                 '那边操作'
                       % ((other or {}).get('name') or current,
                          lead.get('name') or lid)}), 409
    if current == lid:
        entry.pop('lead', None)
        config.setAgentTokens(tokens)
        events.log('lead.token.unbound', lead.get('name') or lid, 'ok',
                   'token=%s' % (entry.get('name') or tokenId),
                   request.remote_addr)
    # 本来就没绑：幂等成功（解绑是收敛操作，不报错）
    return jsonify({'lead': lead})


@blueprint.route('/api/settings/leads/<lid>/task', methods=['POST'])
def bindLeadTask(lid):
    """绑定托管任务（补 1）：该主管的托管会话 = 这个任务（kind 置 hosted）。

    只认网页会话（同 /api/settings/leads*）；任务不存在 404；已 closed/
    cancelled 400；已被别的主管绑定 409（一个任务最多一个主管）。任务自己的
    lead 等于本主管也允许绑——自唤醒死循环在触发点统一拦（补 2），不在入口拦。
    """
    lead = leads_store.get(lid)
    if lead is None:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    data = request.get_json(force=True, silent=True) or {}
    taskId = str(data.get('taskId') or '').strip()
    if not taskId:
        return jsonify({'error': '缺少 taskId（要绑到该主管的任务 id）'}), 400
    tasks_store.repo.load()
    task = tasks_store.repo.get(taskId)
    if task is None:
        return jsonify({'error': '任务不存在: %s' % taskId}), 404
    if (task.get('status') or '') in ('closed', 'cancelled'):
        return jsonify({'error': '任务 %s 已结束（%s），不能绑成托管任务'
                       % (taskId, task.get('status'))}), 400
    for other in leads_store.list():
        if other.get('id') != lid and str(other.get('taskId') or '') == taskId:
            return jsonify({'error': '任务 %s 已绑到主管 %s——一个任务最多被一个'
                                     '主管绑定，先从那边解绑'
                           % (taskId, other.get('name') or other.get('id'))}), 409
    updated, err = leads_store.bindTask(lid, taskId)
    if err == leads_store.NOT_FOUND:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    if err:
        return jsonify({'error': err}), 400
    events.log('lead.task.bound', updated.get('name') or lid, 'ok',
               'task=%s' % taskId, request.remote_addr)
    return jsonify({'lead': updated})


@blueprint.route('/api/settings/leads/<lid>/task', methods=['DELETE'])
def unbindLeadTask(lid):
    """解绑托管任务（补 1）：taskId 清空、kind 回 external；幂等。"""
    lead = leads_store.get(lid)
    if lead is None:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    updated, err = leads_store.unbindTask(lid)
    if err == leads_store.NOT_FOUND:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    if err:
        return jsonify({'error': err}), 400
    if str(lead.get('taskId') or ''):
        events.log('lead.task.unbound', updated.get('name') or lid, 'ok',
                   'task=%s' % lead.get('taskId'), request.remote_addr)
    return jsonify({'lead': updated})


@blueprint.route('/api/settings/leads/<lid>/inbox', methods=['POST'])
def humanInbox(lid):
    """用户→主管（P3-6）：网页会话说话，落一条 dir='up', kind='human' 条目。

    托管主管立即唤醒（不等合并窗口——人类的话优先，leads_inbox.wakeNow）；
    外部主管下次长轮询自然看到。审计 lead.inbox.human。
    """
    lead = leads_store.get(lid)
    if lead is None:
        return jsonify({'error': '主管不存在: %s' % lid}), 404
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    text = str(data.get('text') or '').strip()
    if not text:
        return jsonify({'error': 'text 不能为空'}), 400
    seq = leads_inbox.append(lid, 'up', 'human', text, '',
                             maxLen=leads_inbox.HUMAN_MAX_TEXT)
    events.log('lead.inbox.human', lead.get('name') or lid, 'ok',
               text[:120], request.remote_addr)
    leads_inbox.wakeNow(lid)
    return jsonify({'ok': True, 'seq': seq})


@blueprint.route('/api/agent/lead')
def agentLead():
    """令牌通道自查（Q4）：任何有效令牌可问"我绑了哪个主管"。

    绑了 → {lead: {id, name, project, kind, parent, status}}；
    没绑 → {lead: null}；绑定悬空（主管记录被手删）→
    {lead: null, danglingLead: 旧主管 id}。建任务时的悬空 403 语义不变。
    """
    agent = agent_api.agentFromRequest()
    if agent is None:
        return jsonify({'error': 'unauthorized (需要 X-Agent-Token)'}), 401
    bound = str(agent.get('lead') or '')
    lead = leads_store.get(bound)
    if lead is None:
        if bound:
            return jsonify({'lead': None, 'danglingLead': bound})
        return jsonify({'lead': None})
    return jsonify({'lead': _agentLeadBody(lead)})


@blueprint.route('/api/agent/lead', methods=['POST'])
def agentLeadRegister():
    """令牌通道自助成为主管（批次 SR）：全权令牌给自己建主管并绑自己。

    判断依据：全权令牌本来就等于这台机器的完整控制权（能执行任意命令），
    让它给**自己**建一个 external 主管不增加任何权限。受限令牌 403
    {"error", "need": "full"}；联邦/设备令牌同样 403——它们不是 config.
    agentTokens 里的条目，绑上去只会悬空。调用令牌已绑主管 → 409 并带回
    已绑的主管（同名再调 200，幂等友好；不同名才 409）；绑定悬空时先清理
    失效绑定并审计，再按未绑定规则注册，响应带 clearedDangling=旧主管 id；
    与现有非 retired 主管重名 → 409。只绑调用令牌自己：不能绑别的令牌，
    不能改别的主管。
    注册成功时顺手认领：该令牌之前建的、lead 为空的任务改记到新主管
    （未结束的全认，已结束的只认最近 7 天内的），返回体带 claimed: N。
    审计 lead.self_registered（令牌名、主管 id、名字、认领数）。
    """
    agent = agent_api.agentFromRequest()
    if agent is None:
        return jsonify({'error': 'unauthorized (需要 X-Agent-Token)'}), 401
    denied = agent_api.scopeDenied(agent, agent_api.SCOPE_FULL)
    if denied is not None:
        return denied
    if str(agent.get('kind') or '') in ('federation', 'device'):
        return jsonify({'error': '只有设置页签发的智能体令牌能自助成为主管'
                                 '（联邦/设备令牌不行）'}), 403
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    name, err = leads_store.cleanName(data.get('name'))
    if err:
        return jsonify({'error': err}), 400
    project, err = leads_store.cleanProject(data.get('project'))
    if err:
        return jsonify({'error': err}), 400
    bound = str(agent.get('lead') or '')
    clearedDangling = ''
    if bound:
        lead = leads_store.get(bound)
        if lead is None:
            tokens, entry = _findAgentToken(agent)
            if entry is None:
                return jsonify({'error': '令牌不存在: %s' %
                                (agent.get('id') or agent.get('name'))}), 404
            entry.pop('lead', None)
            config.setAgentTokens(tokens)
            events.log('lead.token.unbound', bound, 'ok',
                       'token=%s reason=dangling' % (entry.get('name') or agent.get('id') or ''),
                       request.remote_addr)
            clearedDangling = bound
        else:
            if str(lead.get('name') or '') != name:
                return jsonify({'error': '该令牌已绑定主管 %s——一个令牌最多绑一个'
                                         '主管；同名再调是幂等查询，换名字请先在'
                                         '设置页解绑' % (lead.get('name') or bound),
                                'lead': _agentLeadBody(lead)}), 409
            return jsonify({'lead': _agentLeadBody(lead)}), 200
    if any(str(l.get('name') or '') == name
           and (l.get('status') or '') != 'retired' for l in leads_store.list()):
        return jsonify({'error': '已存在同名主管: %s（换个名字，审计才分得清'
                                 '是谁）' % name}), 409
    lead, err = leads_store.create(name, project)
    if err:   # 并发下抢先建同名：仍按 409 说清，其余是校验失败
        return jsonify({'error': err}), 409 if '同名' in err else 400
    tokens = config.getAgentTokens()
    entry = next((t for t in tokens
                  if str(t.get('id') or '') == str(agent.get('id') or '')), None)
    if entry is None:   # 理论不可达：能走到这的必是 agentTokens 里的条目
        return jsonify({'error': '令牌不存在: %s' % agent.get('id')}), 404
    entry['lead'] = lead['id']
    config.setAgentTokens(tokens)
    claimed = _claimOwnTasks(str(agent.get('name') or ''), lead['id'])
    events.log('lead.self_registered', lead['name'], 'ok',
               'token=%s lead=%s name=%s claimed=%d'
               % (agent.get('name') or '', lead['id'], lead['name'], claimed),
               request.remote_addr)
    body = {'lead': _agentLeadBody(lead), 'claimed': claimed}
    if clearedDangling:
        body['clearedDangling'] = clearedDangling
    return jsonify(body), 201
