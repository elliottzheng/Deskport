# -*- coding: utf-8 -*-
"""Gemini 复审安全尾项: fed_apply zip-slip / 直连票据端点分档 /
GET /api/settings/projects 只读放行与注释一致。"""
import hashlib
import importlib.util
import os
import zipfile

import pytest

import config as configMod
from modules.federation.ws import direct_ticket_allows

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_apply():
    spec = importlib.util.spec_from_file_location(
        'fed_apply_tail', os.path.join(REPO, 'tools', 'fed_apply.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize('rel', ['../evil.py', 'a/../../evil.py',
                                 '/abs/evil.py', 'C:/evil.py',
                                 '..\\evil.py', 'a\\..\\..\\evil.py',
                                 '', '..', 'a/../..'])
def test_safe_rel_rejects_traversal(rel):
    with pytest.raises(ValueError):
        _load_apply().safeRel(rel)


def test_safe_join_stays_under_base(tmp_path):
    mod = _load_apply()
    base = tmp_path / 'staging'
    base.mkdir()
    assert mod.safeJoin(str(base), 'modules/x.py').startswith(str(base))
    with pytest.raises(ValueError):
        mod.safeJoin(str(base), '../outside.py')


def test_apply_bundle_zip_slip_writes_nothing_outside(tmp_path):
    mod = _load_apply()
    root = tmp_path / 'root'
    staging = tmp_path / 'staging'
    root.mkdir()
    evil_zip = tmp_path / 'evil.zip'
    with zipfile.ZipFile(evil_zip, 'w') as z:
        z.writestr('ok.py', 'x=1')
        z.writestr('../evil.py', 'pwned')
    with pytest.raises(ValueError):
        mod.applyBundle(str(evil_zip), str(root), str(staging))
    assert not (tmp_path / 'evil.py').exists()
    assert not (root / 'evil.py').exists()
    # 正常包照常落盘
    good_zip = tmp_path / 'good.zip'
    with zipfile.ZipFile(good_zip, 'w') as z:
        z.writestr('modules/ok.py', 'x=1')
        z.writestr('app.py', 'x=2')
    assert mod.applyBundle(str(good_zip), str(root), str(staging)) == \
        ['modules/ok.py', 'app.py']
    assert (root / 'modules' / 'ok.py').read_text() == 'x=1'


def test_direct_ticket_tier_endpoint_mapping():
    # read: GET 只读端点放行, 写与管理面拒
    assert direct_ticket_allows('read', 'GET', '/api/agent/hosts')[0]
    assert direct_ticket_allows(
        'read', 'GET', '/api/agent/federation/update-status')[0]
    assert direct_ticket_allows('read', 'GET', '/api/agent/skills')[0]
    assert not direct_ticket_allows('read', 'POST', '/api/agent/ssh/exec')[0]
    assert not direct_ticket_allows(
        'read', 'GET', '/api/agent/federation/invite')[0]
    # write: 业务写放行, 管理面拒 (不再直接 SCOPE_FULL)
    assert direct_ticket_allows('write', 'POST', '/api/agent/ssh/exec')[0]
    assert direct_ticket_allows('write', 'POST', '/api/agent/sftp/put')[0]
    assert direct_ticket_allows('write', 'GET', '/api/agent/hosts')[0]
    for path in ('/api/agent/federation/invite',
                 '/api/agent/federation/remove-member',
                 '/api/agent/federation/direct-ticket',
                 '/api/agent/federation/update-all',
                 '/api/agent/announce', '/api/agent/lead'):
        assert not direct_ticket_allows('write', 'POST', path)[0], path
    # full-scope 全放行; deny/未知拒
    assert direct_ticket_allows(
        'full-scope', 'POST', '/api/agent/federation/invite')[0]
    assert not direct_ticket_allows('deny', 'GET', '/api/agent/hosts')[0]
    assert not direct_ticket_allows('', 'GET', '/api/agent/hosts')[0]


def test_require_agent_scope_ticket_tiers(monkeypatch):
    """requireAgentScope 入口: read 票据 GET 放行 (曾 401), write 票据
    打管理端点 403 (曾直接 SCOPE_FULL), 合成条目 scopes 非空。"""
    from flask import Flask, g
    from modules.agent_api import requireAgentScope
    app = Flask(__name__)

    def call(tier, method, path):
        with app.test_request_context(path, method=method):
            g.directTicketTier = tier
            g.agentTokenName = 'lead:1'
            agent, err = requireAgentScope()
            return agent, (err[1] if err else None)

    agent, code = call('read', 'GET', '/api/agent/hosts')
    assert agent and agent['scopes'] == ['direct-ticket:read'] and code is None
    agent, code = call('read', 'POST', '/api/agent/ssh/exec')
    assert agent is None and code == 403
    agent, code = call('write', 'POST', '/api/agent/ssh/exec')
    assert agent and agent['tier'] == 'write'
    agent, code = call('write', 'POST', '/api/agent/federation/invite')
    assert agent is None and code == 403
    agent, code = call('full-scope', 'POST', '/api/agent/federation/invite')
    assert agent is not None and code is None
    agent, code = call('', 'GET', '/api/agent/hosts')
    assert agent is None and code == 401


def test_projects_get_readonly_for_restricted_token(monkeypatch):
    """受限令牌 (upload) GET projects 只读放行, POST/DELETE 仍 403。"""
    token = 'tok-upload-' + 'u' * 16
    monkeypatch.setattr(configMod, 'getAgentTokens', lambda: [{
        'id': 'phone', 'name': '手机上传',
        'tokenHash': hashlib.sha256(token.encode()).hexdigest(),
        'scopes': ['upload']}])
    from app import create_app
    app, _sock = create_app()
    app.config.update(TESTING=True)
    headers = {'X-Agent-Token': token}
    with app.test_client() as c:
        assert c.get('/api/settings/projects',
                     headers=headers).status_code == 200
        assert c.post('/api/settings/projects', json={},
                      headers=headers).status_code == 403
        assert c.delete('/api/settings/projects/x',
                        headers=headers).status_code == 403
        assert c.get('/api/settings/projects').status_code == 401
