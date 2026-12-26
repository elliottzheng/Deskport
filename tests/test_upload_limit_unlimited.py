# -*- coding: utf-8 -*-
"""上传上限：0 = 不限制（hub/成员/手机三条通道一致）。

2026-11-18 主人：「文件上传不要限制大小了」。改为显式 0 表示不限；
缺省亦为 0 不限制（2026-12-26 Zheng: 不要限制文件大小），另一端为 0 时以非零端为准，两端都 0 才不限。
"""
import config
from modules import federation_write as fw


def test_upload_limit_0_means_unlimited(monkeypatch):
    monkeypatch.setattr(config, 'load', lambda: {'federationUploadMaxMB': 0})
    assert fw.uploadLimitMB() == 0


def test_upload_limit_defaults_and_negative(monkeypatch):
    monkeypatch.setattr(config, 'load', lambda: {})
    assert fw.uploadLimitMB() == 0
    monkeypatch.setattr(config, 'load', lambda: {'federationUploadMaxMB': -5})
    assert fw.uploadLimitMB() == 0


def test_member_limit_takes_min_ignoring_zero(monkeypatch):
    from modules import files_federation as ff

    class Resp(object):
        status_code = 200

        def json(self):
            return {'maxUploadMB': 8000}

    class FakeSession(object):
        def get(self, url, **kw):
            return Resp()

    monkeypatch.setattr(ff, '_session', lambda: FakeSession())
    base = {'id': 'b', 'name': 'B', 'base': 'http://x:1', 'token': 't'}

    monkeypatch.setattr(ff.federation_write, 'uploadLimitMB', lambda: 512)
    monkeypatch.setattr(ff, '_limitCache', {})
    assert ff._memberUploadLimitMB(base) == 512      # 两端取小

    monkeypatch.setattr(ff.federation_write, 'uploadLimitMB', lambda: 0)
    monkeypatch.setattr(ff, '_limitCache', {})
    assert ff._memberUploadLimitMB(base) == 8000     # 本机不限 → 以成员声明为准

def test_phone_upload_limit_zero(monkeypatch):
    monkeypatch.setattr(config, 'load', lambda: {'phoneUploadMaxMB': 0})
    assert config.getPhoneUploadMaxMB() == 0
    monkeypatch.setattr(config, 'load', lambda: {})
    assert config.getPhoneUploadMaxMB() == 0