# -*- coding: utf-8 -*-
"""Neon 审 93db610 整改回归：peer 收发权限门/413/频控前置/先落盘后
落箱/配额 GC/摘要上限/contentType 降级/路径穿越。env 夹具复用
test_agent_peer（双令牌双主管 e2e 环境）。
"""
import base64
import json
import os
import time

from modules import agent_peer, lead_notices, leads_inbox, leads_store
from modules import peer_attachments as pa
from test_agent_peer import env  # noqa: F401  夹具复用（仓库先例）


def _post(app, body, token):
    return app.test_client().post(
        '/api/agent/message', data=json.dumps(body),
        content_type='application/json', headers={'X-Agent-Token': token})


def _attach(name='a.txt', ctype='text/plain', data=b'hello'):
    return {'name': name, 'contentType': ctype,
            'dataBase64': base64.b64encode(data).decode()}


def _restrictedToken(env, bindLeadId=None):
    """建 share 受限令牌（可选绑主管），返回明文 token。"""
    resp = env['client'].post(
        '/api/settings/agent-tokens',
        data=json.dumps({'name': '受限', 'scopes': ['share']}),
        content_type='application/json')
    assert resp.status_code == 200, resp.get_json()
    if bindLeadId:
        r = env['client'].post(
            '/api/settings/leads/%s/tokens' % bindLeadId,
            data=json.dumps({'tokenId': resp.get_json()['id']}),
            content_type='application/json')
        assert r.status_code == 200, r.get_json()
    return resp.get_json()['token']


# ------------------------------------------------------------ P0-1 权限门

def test_restricted_token_cannot_send_or_download(env):
    # 先正常发一条带附件，拿到 seq
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': '见附件',
                           'attachments': [_attach()]}, env['tokA'])
    assert r.status_code == 202, r.get_json()
    seq = r.get_json()['seq']
    tok = _restrictedToken(env, bindLeadId=env['leadB']['id'])
    # 受限令牌发消息 403（旧版 202）
    assert _post(env['app'], {'to': env['leadA']['id'], 'text': 'x'},
                 tok).status_code == 403
    # 受限令牌（即使绑了收方主管）下载附件 403（旧版 200）
    dl = env['app'].test_client().get(
        '/api/agent/leads/inbox/%d/attachments/0' % seq,
        headers={'X-Agent-Token': tok})
    assert dl.status_code == 403


def test_inactive_bound_lead_cannot_send_or_download(env):
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': '见附件',
                           'attachments': [_attach()]}, env['tokA'])
    seq = r.get_json()['seq']
    leads_store.update(env['leadB']['id'], {'status': 'paused'})
    dl = env['app'].test_client().get(
        '/api/agent/leads/inbox/%d/attachments/0' % seq,
        headers={'X-Agent-Token': env['tokB']})
    assert dl.status_code == 403          # 收方主管非 active 不可下载
    leads_store.update(env['leadA']['id'], {'status': 'retired'})
    assert _post(env['app'], {'to': env['leadB']['id'], 'text': 'x'},
                 env['tokA']).status_code == 403   # 发送方主管停用停发


# ------------------------------------------------- P0-2 体积/频控/解码前校验

def test_oversized_body_413(env):
    body = {'to': env['leadB']['id'], 'text': 'x',
            'attachments': [_attach(data=b'x' * (13 * 1024 * 1024))]}
    assert _post(env['app'], body, env['tokA']).status_code == 413


def test_b64_length_checked_before_decode(env):
    # 字符串长度已超单文件上限：不解码直接 400（内容本身也是非法 b64，
    # 若先解码会报「非法」——断言报的是超限，证明长度校验在前）
    att = {'name': 'big', 'dataBase64': '!' * (4 * ((5 * 1024 * 1024 + 2) // 3) + 4)}
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': 'x',
                           'attachments': [att]}, env['tokA'])
    assert r.status_code == 400 and '上限' in r.get_json()['error']


def test_rate_limit_counts_invalid_requests(env):
    # 频控前置：非法请求也计数，刷满后正常请求同样 429
    for _ in range(agent_peer.RATE_PER_MIN):
        assert _post(env['app'], {'to': env['leadB']['id'], 'text': 'x',
                                  'attachments': [{'name': 'a',
                                                   'dataBase64': '!!!'}]},
                     env['tokA']).status_code == 400
    assert _post(env['app'], {'to': env['leadB']['id'], 'text': '正常'},
                 env['tokA']).status_code == 429


# ------------------------------------------------------- P0-3 先落盘后落箱

def test_store_failure_no_inbox_entry(env, monkeypatch):
    def boom(leadId, files):
        raise OSError('disk full')
    monkeypatch.setattr(pa, 'storeBatch', boom)
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': '见附件',
                           'attachments': [_attach()]}, env['tokA'])
    assert r.status_code == 500
    assert leads_inbox.readAll(env['leadB']['id']) == []   # 不落箱可重试


def test_entry_has_attachments_atomically(env):
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': '见附件',
                           'attachments': [_attach()]}, env['tokA'])
    assert r.status_code == 202
    entry = leads_inbox.readAll(env['leadB']['id'])[0]
    assert entry['attachments'][0]['batch']     # 落箱即带附件，无二次回写
    assert r.get_json()['attachments'][0]['downloadUrl'].endswith(
        '/attachments/0')


# ------------------------------------------------------------ P0-4 配额/GC

def test_lead_quota_413(env, monkeypatch):
    monkeypatch.setattr(pa, 'LEAD_QUOTA_BYTES', 4)
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': 'x',
                           'attachments': [_attach(data=b'12345')]},
              env['tokA'])
    assert r.status_code == 413
    assert leads_inbox.readAll(env['leadB']['id']) == []


def test_truncation_and_delete_and_gc_clean_attachments(env):
    leadB = env['leadB']['id']
    r = _post(env['app'], {'to': leadB, 'text': '见附件',
                           'attachments': [_attach()]}, env['tokA'])
    batch = r.get_json()['attachments'][0]['batch']
    folder = os.path.join(str(env['tmp']), 'state', 'peer_attachments', leadB)
    assert os.path.isdir(os.path.join(folder, batch))
    # 截头：灌满 500 条把带附件条目截掉 → 批次目录联动删除
    for i in range(leads_inbox.MAX_ENTRIES):
        leads_inbox.append(leadB, 'up', 'notice', 'n%d' % i)
    assert not os.path.exists(os.path.join(folder, batch))
    # 孤儿 GC：无引用且过宽限期的目录被回收，宽限期内保留
    orphan = os.path.join(folder, 'a' * 32)
    os.makedirs(orphan)
    assert pa.gcLead(leadB, entries=[], force=True) == 0
    old = time.time() - pa.GC_GRACE_SEC - 10
    os.utime(orphan, (old, old))
    assert pa.gcLead(leadB, entries=[], force=True) == 1
    assert not os.path.exists(orphan)
    # 主管删除：整目录清理
    r = _post(env['app'], {'to': leadB, 'text': '再来',
                           'attachments': [_attach()]}, env['tokA'])
    assert os.path.isdir(folder)
    assert leads_store.remove(leadB) is True
    assert not os.path.exists(folder)


# ------------------------------------------------- P1-1 20000 整/摘要上限

def test_exact_20000_not_truncated(env, monkeypatch):
    text = '汉' * 20000
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': text},
              env['tokA'])
    assert r.status_code == 202, r.get_json()
    entry = leads_inbox.readAll(env['leadB']['id'])[0]
    assert entry['text'].endswith(text)
    # 超长发送方名（70 字）前缀不占正文额度：尾字不丢
    agent = {'name': '名' * 70, 'lead': env['leadA']['id'], 'kind': ''}
    monkeypatch.setattr(agent_peer, '_guard',
                        lambda requireLead=False: (agent, None, None))
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': text},
              env['tokA'])
    assert r.status_code == 202, r.get_json()
    entry = leads_inbox.readAll(env['leadB']['id'])[-1]
    assert entry['text'] == '【%s】%s' % ('名' * 70, text)


def test_summary_text_capped():
    entries = [{'seq': i + 1, 'kind': 'peer', 'text': '汉' * 20000}
               for i in range(30)]
    summary = lead_notices.summaryText(entries, 0)
    assert len(summary) <= lead_notices.SUMMARY_MAX + 200
    assert '全文' in summary


# ---------------------------------------------- P1-2 contentType/降级/nosniff

def test_content_type_sanitized_and_downgraded(env):
    assert pa.cleanContentType('text/html,text/plain') == \
        'application/octet-stream'          # 逗号不放行
    assert pa.cleanContentType('text/html') == 'application/octet-stream'
    assert pa.cleanContentType('image/svg+xml') == 'application/octet-stream'
    assert pa.cleanContentType('text/plain') == 'text/plain'
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': 'x',
                           'attachments': [_attach(
                               name='x.html', ctype='text/html',
                               data=b'<script>1</script>')]}, env['tokA'])
    seq = r.get_json()['seq']
    dl = env['app'].test_client().get(
        '/api/agent/leads/inbox/%d/attachments/0' % seq,
        headers={'X-Agent-Token': env['tokB']})
    assert dl.status_code == 200
    assert dl.headers['Content-Type'].startswith('application/octet-stream')
    assert dl.headers['X-Content-Type-Options'] == 'nosniff'
    assert 'attachment' in dl.headers['Content-Disposition']


# ------------------------------------------------------------ P1-3 穿越

def test_safe_name_traversal():
    assert pa.safeName('..') == 'attachment'
    assert pa.safeName('../..') == 'attachment'
    assert pa.safeName('...') == 'attachment'
    assert pa.safeName('a.txt.') == 'a.txt'        # 尾点剥掉
    assert pa.safeName('a\x7fb') == 'a_b'          # DEL 净化
    assert pa.safeName('../../etc/passwd') == 'passwd'
    assert pa.validLeadId('../x') is False
    assert pa.validLeadId('ld_ab12cd34') is True


def test_download_symlink_escape_blocked(env):
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': 'x',
                           'attachments': [_attach()]}, env['tokA'])
    seq = r.get_json()['seq']
    meta = leads_inbox.readAll(env['leadB']['id'])[0]['attachments'][0]
    path = pa.resolveDownload(env['leadB']['id'], seq, meta, 0)
    assert path and os.path.isfile(path)
    assert oct(os.stat(path).st_mode)[-3:] == '600'
    # 把附件文件换成指向根外的符号链接 → 拒绝下载
    secret = os.path.join(str(env['tmp']), 'secret.txt')
    with open(secret, 'w') as f:
        f.write('secret')
    os.unlink(path)
    os.symlink(secret, path)
    assert pa.resolveDownload(env['leadB']['id'], seq, meta, 0) is None
    dl = env['app'].test_client().get(
        '/api/agent/leads/inbox/%d/attachments/0' % seq,
        headers={'X-Agent-Token': env['tokB']})
    assert dl.status_code == 404


def test_zero_byte_attachment_allowed(env):
    r = _post(env['app'], {'to': env['leadB']['id'], 'text': '空附件',
                           'attachments': [_attach(data=b'')]},
              env['tokA'])
    assert r.status_code == 202
    assert r.get_json()['attachments'][0]['size'] == 0
