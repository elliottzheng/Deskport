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
