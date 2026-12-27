# -*- coding: utf-8 -*-
"""Deskport CLI 统一 versioned JSON envelope（Dot CLI 改进③）。

全局 --json（或任一子命令的 --json，flags 一致）时 stdout 只输出一个
envelope：成功 {"version":1,"ok":true,"data":...}；失败
{"version":1,"ok":false,"error":{"code":...,"message":...}}，HTTP 层
失败另带 error.httpStatus，服务端自带 code 时原样透传。部分成功
（如 peer 消息已落箱但附件未确认）error 旁可带 data 说明已完成部分。
进程退出码与 envelope 分工：ok 表示 CLI/API 操作本身成败；命令类
结果（exec 退出码、job 状态）在 data 里，exec 同步模式进程退出码仍
镜像命令退出码（超时 124），shell 管道语义不变。

非 --json 模式行为与旧版一致：结果 JSON 原样打印、摘要表格、错误
一行人话到 stderr。CliExit 是 SystemExit 子类：str(e) 是人话消息
（旧调用方/测试按 SystemExit 捕获不受影响），结构化字段供 main
渲染 envelope。
"""
import json
import sys

VERSION = 1
_JSON_MODE = False


class CliExit(SystemExit):
    """带结构化错误字段的退出：code/message/httpStatus/data/exit_code。"""

    def __init__(self, message, code='cli_error', http_status=None,
                 data=None, exit_code=1):
        super().__init__(message)
        self.message = str(message)
        self.code = code
        self.http_status = http_status
        self.data = data
        self.exit_code = exit_code


def set_json_mode(enabled):
    global _JSON_MODE
    _JSON_MODE = bool(enabled)


def json_mode():
    return _JSON_MODE


def envelope_ok(data):
    return {'version': VERSION, 'ok': True, 'data': data}


def envelope_error(exc):
    if isinstance(exc, CliExit):
        error = {'code': exc.code, 'message': exc.message}
        if exc.http_status is not None:
            error['httpStatus'] = exc.http_status
        out = {'version': VERSION, 'ok': False, 'error': error}
        if exc.data is not None:
            out['data'] = exc.data
        return out
    return {'version': VERSION, 'ok': False,
            'error': {'code': 'cli_error', 'message': str(exc)}}


def out(result):
    """结果输出唯一漏斗：--json 包 envelope，否则原样 JSON。"""
    if _JSON_MODE:
        print(json.dumps(envelope_ok(result), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


def render_exit(exc):
    """main 顶层渲染 CliExit/SystemExit(字符串)：返回进程退出码。"""
    if _JSON_MODE:
        print(json.dumps(envelope_error(exc), ensure_ascii=False, indent=2))
    else:
        if isinstance(exc, CliExit) and exc.data is not None:
            out(exc.data)
        print(str(exc), file=sys.stderr)
    if isinstance(exc, CliExit):
        return exc.exit_code
    return exc.code if isinstance(exc.code, int) else 1


# ---------------------------------------------------------------- 附件核查
# peer-message --attach 响应核查与 inbox-attachment 下载（Neon P1-5/P1-6）：
# 错误一律 CliExit 带 code/httpStatus，--json envelope 不丢契约。

def verify_peer_attachments(expect, result):
    """expect=[{name,size,sha256}]，result 为服务端响应；不符抛 CliExit。

    区分三类：数量不符/字段不符 = attachment_unconfirmed；响应带附件
    但无 sha256 字段（4aec0ca 旧服务端）= attachment_unconfirmed_legacy，
    消息与附件多半已落箱，勿盲目重发（会重复），先升级服务端。"""
    got = (result or {}).get('attachments') or []
    if not isinstance(got, list) or any(
            not isinstance(g, dict) for g in got):
        got = []
    if len(got) != len(expect):
        raise CliExit('错误: 服务端未确认附件完整性（数量不符: 期望 %d，'
                      '响应 %d）；消息 seq=%s 已落箱但附件未确认送达'
                      % (len(expect), len(got), (result or {}).get('seq')),
                      code='attachment_unconfirmed', data=result)
    legacy = [e['name'] for e, g in zip(expect, got)
              if not g.get('sha256')]
    bad = [e['name'] for e, g in zip(expect, got)
           if g.get('sha256') and (g.get('sha256') != e['sha256']
                                   or g.get('size') != e['size'])]
    if bad:
        raise CliExit('错误: 服务端未确认附件完整性（sha256/size 不符: '
                      '%s）；消息 seq=%s 已落箱但附件未确认送达'
                      % (', '.join(bad), (result or {}).get('seq')),
                      code='attachment_unconfirmed', data=result)
    if legacy:
        raise CliExit('错误: 服务端未返回附件 sha256（疑似旧版本服务端，'
                      '附件 %s）；消息 seq=%s 与附件多半已落箱，请勿盲目'
                      '重发，先升级服务端再核查'
                      % (', '.join(legacy), (result or {}).get('seq')),
                      code='attachment_unconfirmed_legacy', data=result)


def download_attachment(base, token, seq, idx, out_path, expect_sha256=''):
    """下载收件箱附件并核查后原子落盘，返回 {ok,out,size,sha256}。

    默认强校验响应头 X-Deskport-Attachment-Sha256/-Size（存在时）；
    --expect-sha256 须 64 位 hex；HTTP 错误保留 httpStatus 与服务端
    code；outDir 不存在自动创建，写失败转 CliExit 不吐 traceback。"""
    import hashlib
    import os
    import re
    import tempfile
    import urllib.error
    import urllib.request
    expect = str(expect_sha256 or '').strip().lower()
    if expect and not re.fullmatch(r'[0-9a-f]{64}', expect):
        raise CliExit('错误: --expect-sha256 须为 64 位 hex（当前 %r）'
                      % expect_sha256, code='invalid_argument')
    req = urllib.request.Request(
        base.rstrip('/') + '/api/agent/leads/inbox/%d/attachments/%d'
        % (seq, idx), headers={'X-Agent-Token': token})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
            headers = getattr(resp, 'headers', None) or {}
    except urllib.error.HTTPError as e:
        body = {}
        try:
            body = json.loads(e.read().decode('utf-8', 'replace'))
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        raise CliExit('错误: 附件下载失败 HTTP %d %s'
                      % (e.code, body.get('error') or e.reason or ''),
                      code=str(body.get('code') or 'http_error'),
                      http_status=e.code, data=body or None)
    except (urllib.error.URLError, OSError) as e:
        raise CliExit('错误: 附件下载失败 %s' % e,
                      code='download_failed')
    digest = hashlib.sha256(data).hexdigest()
    head_sha = str(headers.get('X-Deskport-Attachment-Sha256')
                   or '').strip().lower()
    head_size = str(headers.get('X-Deskport-Attachment-Size')
                    or '').strip()
    if head_sha and head_sha != digest:
        raise CliExit('错误: 附件 sha256 与响应头不符（响应头 %s，实际 '
                      '%s），未落盘' % (head_sha, digest),
                      code='attachment_sha256_mismatch',
                      data={'size': len(data), 'sha256': digest})
    if head_size:
        try:
            size_ok = int(head_size) == len(data)
        except ValueError:
            size_ok = False
        if not size_ok:
            raise CliExit('错误: 附件 size 与响应头不符（响应头 %s，实际 '
                          '%d），未落盘' % (head_size, len(data)),
                          code='attachment_size_mismatch',
                          data={'size': len(data), 'sha256': digest})
    if expect and expect != digest:
        raise CliExit('错误: 附件 sha256 不符（期望 %s，实际 %s），未落盘'
                      % (expect, digest),
                      code='attachment_sha256_mismatch',
                      data={'size': len(data), 'sha256': digest})
    out_dir = os.path.dirname(os.path.abspath(out_path))
    tmp = None
    try:
        os.makedirs(out_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=out_dir, prefix='.tmp-attach-')
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.replace(tmp, out_path)
        tmp = None
    except OSError as e:
        raise CliExit('错误: 附件落盘失败 %s' % e, code='output_error',
                      data={'size': len(data), 'sha256': digest})
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    return {'ok': True, 'out': out_path, 'size': len(data),
            'sha256': digest}
