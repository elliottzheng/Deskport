# -*- coding: utf-8 -*-
"""反馈 66885fb6：16MiB SFTP PUT 不再被旧 8MiB 上限截断。"""
import base64
import json

import test_agent_api as api

env = api.env
FakeSftp = api.FakeSftp
installSftp = api.installSftp
TOKEN = api.TOKEN


def test_sftp_put_accepts_16mib(env, monkeypatch):
    fake = FakeSftp()
    fake.dirs.add('/srv')
    installSftp(monkeypatch, fake)
    raw = b'x' * (16 * 1024 * 1024)
    resp = env.client.post('/api/agent/sftp/put',
                           headers={'X-Agent-Token': TOKEN},
                           data=json.dumps({'host': 'office',
                                            'path': '/srv/big.bin',
                                            'contentB64': base64.b64encode(raw).decode()}),
                           content_type='application/json')
    assert resp.status_code == 200, resp.get_json()
    assert fake.files['/srv/big.bin'] == raw
    assert resp.get_json()['size'] == len(raw)
