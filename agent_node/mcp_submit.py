# -*- coding: utf-8 -*-
"""提交面下沉（2026-11-30）：执行方的 submit_result 落在本机 node。

动机：kimi 的 MCP 原来直连 hub 地址——节点→hub 跨网不可达时（隧道 IP
失效/网段变动/防火墙）kimi 加载 MCP 失败后静默无工具，工具清单里直接没有
submit_result，每个工作项都卡 result_missing（主管只能代交）。改为本机提交：

    kimi ──HTTP(127.0.0.1)──> node front ──> 该会话的 worker
                                          │
                                          ├─ 轻校验（必填/类型，权威闸门
                                          │   在 hub 的 task_result.submit）
                                          ├─ 写 <sid>.result.json（worker
                                          │   先死时 front 换手捡回补交）
                                          └─ 写会话 ring ──SSE──> hub
                                                              （穿 SSH 隧道，
                                                               任务层走同一个
                                                               task_result.submit）

本文件两半：
  localMcpServers——front 侧：把 hub 注入的 deskport 条目改写成按会话端点；
  mcpResponse/handleCall——worker 侧：JSON-RPC 协议与 schema（与 hub 的
  task_result_mcp 同源精简）。旧版本 node 没有本文件，注入的 url 原样
  透传——行为与升级前一致（等各节点升级后自动切本地）。
纯标准库；本地/远程/联邦成员同一份代码（节点等价原则）。
"""
import json
import os
import re
import uuid

from acp_session import nowMs

MCP_SERVER_NAME = 'deskport'      # 与 hub 的 task_result_mcp.MCP_SERVER_NAME 对齐
MCP_TOOL_NAME = 'submit_result'
MCP_PROTOCOL_VERSION = '2024-11-05'
MCP_SERVER_INFO = {'name': 'deskport-result-node', 'version': '1.0'}

_TOOL_DESC = {
    'impl': '提交本任务的结构化交付结果（实施方）。交付 = 一次工具调用：'
            'summary/commit/tests 必填，gates/risks/questions 按实际填。'
            '自由文本报告只作补充，不算交付。',
    'verify': '提交本任务的结构化验收结果（验收方）。verdict/target 必填；'
              'rework 时把必须修的点写进 mustFix。自由文本报告只作补充，不算交付。',
    '': '提交本任务的结构化结果：summary 必填，其余自由 data。',
}

# 轻校验的必填项（与 hub 的 task_result_mcp._inputSchema 同源）：深度规则
# 归 hub，这里只让执行方在调用点就看到缺什么。
_REQUIRED = {'impl': ('summary', 'commit', 'tests'),
             'verify': ('verdict', 'target'),
             '': ('summary',)}


# ---------------------------------------------------------------- front 侧

def localMcpServers(mcp_servers, sid, port, token, session_token=''):
    """把 hub 注入的 deskport MCP 条目改写到本机 front 的按会话端点。

    匹配按名字（deskport）或 url 尾巴（/api/mcp）——hub 的注入形状随版本
    微调过，两个条件任一命中就改写，不漏。X-Agent-Token 是 front 的共享
    认证；X-Deskport-Session-Token（新会话才有）把提交能力绑到这一条
    会话链——front /mcp 校验它，持共享令牌的别的进程不能代提交
    （反馈 415ffdb8②）。存量会话无此头，走兼容并记 WARN。
    """
    out = []
    for entry in mcp_servers or []:
        item = dict(entry) if isinstance(entry, dict) else entry
        if isinstance(item, dict) and (
                str(item.get('name') or '') == MCP_SERVER_NAME
                or str(item.get('url') or '').endswith('/api/mcp')):
            item['url'] = 'http://127.0.0.1:%d/api/sessions/%s/mcp' % (port, sid)
            headers = [{'name': 'X-Agent-Token', 'value': token}] if token else []
            if session_token:
                headers.append({'name': 'X-Deskport-Session-Token',
                                'value': session_token})
            item['headers'] = headers
        out.append(item)
    return out


# ---------------------------------------------------------------- worker 侧

def _checkArgs(expects, arguments):
    """与 hub task_result.validate 同级的交付前校验（反馈 de86124d）。

    node 回执只代表本机接收；若这里比 hub 松，hub 异步拒收但执行方已拿到
    成功回执，结果永远不落工作项。数组项/长度/gates/commit 必须一致。
    """
    errors = {}
    for key in _REQUIRED.get(expects, _REQUIRED['']):
        if key not in arguments:
            errors[key] = '必填'
    summary = arguments.get('summary')
    if 'summary' in arguments and (not isinstance(summary, str)
                                   or not summary.strip()):
        errors['summary'] = '必须是非空字符串'
    elif isinstance(summary, str) and len(summary) > 300:
        errors['summary'] = '超长（上限 300 字）'
    commit_key = 'commit' if expects == 'impl' else 'target'
    commit = arguments.get(commit_key)
    if commit_key in arguments and (not isinstance(commit, str)
                                    or not re.match(r'^[0-9a-fA-F]{7,40}$', commit)):
        errors[commit_key] = '需为 7–40 位十六进制（git commit）'
    branch = arguments.get('branch')
    if branch is not None and (not isinstance(branch, str) or len(branch) > 100):
        errors['branch'] = '需为字符串且不超过 100 字'
    tests = arguments.get('tests')
    if 'tests' in arguments:
        if not isinstance(tests, dict):
            errors['tests'] = '必须是对象'
        else:
            for k in ('passed', 'failed', 'skipped'):
                if isinstance(tests.get(k), bool) or not isinstance(tests.get(k), int):
                    errors['tests'] = 'passed/failed/skipped 都必须是整数'
                    break
    gates = arguments.get('gates')
    if gates is not None:
        if not isinstance(gates, dict):
            errors['gates'] = '必须是对象'
        else:
            for k in ('structure', 'frontend'):
                if k in gates and gates[k] not in ('pass', 'fail'):
                    errors['gates'] = '%s 只能是 pass / fail' % k
                    break
    verdict = arguments.get('verdict')
    if 'verdict' in arguments and verdict not in ('pass', 'rework', 'needs_judgment'):
        errors['verdict'] = '必须是 pass / rework / needs_judgment'
    for key, limit in (('risks', 200), ('questions', 300), ('mustFix', 300),
                       ('suggest', 300), ('evidence', 300), ('unverified', 300)):
        if key not in arguments:
            continue
        value = arguments[key]
        if not isinstance(value, list):
            errors[key] = '需为字符串数组'
        elif any(not isinstance(item, str) for item in value):
            errors[key] = '数组每项必须为字符串'
        elif any(len(item) > limit for item in value):
            errors[key] = '数组项超长（上限 %d 字）' % limit
    return errors


def _schemaStr(desc):
    return {'type': 'string', 'description': desc}


def inputSchema(expects):
    """tools/list 的入参 schema（hub 的 task_result_mcp._inputSchema 精简版）。"""
    if expects == 'impl':
        return {
            'type': 'object',
            'properties': {
                'summary': _schemaStr('本次交付摘要（≤300 字）'),
                'commit': _schemaStr('本地 commit（7–40 位十六进制）'),
                'branch': _schemaStr('分支名（可选）'),
                'tests': {'type': ['object', 'string'],
                          'properties': {'passed': {'type': 'integer', 'minimum': 0},
                                         'failed': {'type': 'integer', 'minimum': 0},
                                         'skipped': {'type': 'integer', 'minimum': 0}},
                          'required': ['passed', 'failed', 'skipped'],
                          'description': '测试统计（三项都是整数）'},
                'gates': {'type': ['object', 'string'],
                          'properties': {'structure': {'type': 'string',
                                                        'enum': ['pass', 'fail']},
                                         'frontend': {'type': 'string',
                                                      'enum': ['pass', 'fail']}},
                          'description': '门禁结果（可选，pass/fail）'},
                'risks': {'type': ['array', 'string'],
                          'items': _schemaStr('一条风险（≤200 字）'),
                          'description': '风险与未决事项（可选）'},
                'questions': {'type': ['array', 'string'],
                              'items': _schemaStr('一个需要主管判断的问题'),
                              'description': '需要主管拍板的问题（有内容即表示需要判断）'},
            },
            'required': ['summary', 'commit', 'tests'],
        }
    if expects == 'verify':
        return {
            'type': 'object',
            'properties': {
                'summary': _schemaStr('验收摘要（可选，≤300 字）'),
                'verdict': {'type': 'string',
                            'enum': ['pass', 'rework', 'needs_judgment'],
                            'description': '验收结论'},
                'target': _schemaStr('被验收的 commit（7–40 位十六进制）'),
                'mustFix': {'type': ['array', 'string'],
                            'items': _schemaStr('一个必须修的问题（≤300 字）')},
                'suggest': {'type': ['array', 'string'],
                            'items': _schemaStr('一条建议（≤300 字）')},
                'evidence': {'type': ['array', 'string'],
                             'items': _schemaStr('一条证据（≤300 字）')},
                'unverified': {'type': ['array', 'string'],
                               'items': _schemaStr('一条没验到的点（≤300 字）')},
            },
            'required': ['verdict', 'target'],
        }
    return {
        'type': 'object',
        'properties': {
            'summary': _schemaStr('结果摘要（≤300 字）'),
            'data': {'type': ['object', 'string'], 'description': '自由补充数据（≤8KB，可选）'},
        },
        'required': ['summary'],
    }


def _result(mid, result):
    return {'jsonrpc': '2.0', 'id': mid, 'result': result}


def _error(mid, code, message):
    return {'jsonrpc': '2.0', 'id': mid,
            'error': {'code': code, 'message': message}}


def _toolError(mid, text):
    return _result(mid, {'content': [{'type': 'text', 'text': text}],
                         'isError': True})


_OBJECT_FIELDS = ('tests', 'gates', 'data')
_ARRAY_FIELDS = ('risks', 'questions', 'mustFix', 'suggest', 'evidence',
                 'unverified')


def _normalizeArgs(args):
    """kimi 有时把嵌套对象/数组序列化成 JSON 字符串再发 MCP（反馈
    7927d68e：schema 在调用前按 object/array 拒）。schema 已允许 string，
    这里在落盘前还原成对象/数组；解析失败仍交给 _checkArgs 报错。"""
    out = dict(args)
    for key in _OBJECT_FIELDS + _ARRAY_FIELDS:
        value = out.get(key)
        if not isinstance(value, str):
            continue
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            continue
        if key in _OBJECT_FIELDS and isinstance(parsed, dict):
            out[key] = parsed
        elif key in _ARRAY_FIELDS and isinstance(parsed, list):
            out[key] = parsed
    return out


def handleCall(body, expects, sid, session, data_dir):
    """处理一次 JSON-RPC 调用；返回 (status, payload)。

    tools/call 成功时：结果落盘（<sid>.result.json，front 换手捡回用）+
    写会话 ring（hub 的 SSE 流原样推回）。session 需有 ring/kimi_session_id/
    last_active；校验失败不落盘不写 ring，isError 带逐字段 errors。
    """
    if not isinstance(body, dict):
        return 400, _error(None, -32700,
                           'parse error：请求体必须是 JSON-RPC 对象')
    mid = body.get('id')
    method = body.get('method') or ''
    if method.startswith('notifications/'):
        return 202, {}
    if method == 'initialize':
        return 200, _result(mid, {
            'protocolVersion': MCP_PROTOCOL_VERSION,
            'capabilities': {'tools': {}},
            'serverInfo': MCP_SERVER_INFO})
    if method == 'ping':
        return 200, _result(mid, {})
    if method == 'tools/list':
        return 200, _result(mid, {'tools': [{
            'name': MCP_TOOL_NAME,
            'description': _TOOL_DESC.get(expects, _TOOL_DESC['']),
            'inputSchema': inputSchema(expects)}]})
    if method != 'tools/call':
        return 200, _error(mid, -32601, '未知方法 %s' % method)
    params = body.get('params') or {}
    name = params.get('name') or ''
    if name != MCP_TOOL_NAME:
        return 200, _toolError(mid, '未知工具 %s（本服务只提供 %s）'
                               % (name, MCP_TOOL_NAME))
    arguments = params.get('arguments')
    if not isinstance(arguments, dict):
        return 200, _toolError(mid, 'arguments 必须是 JSON 对象')
    arguments = _normalizeArgs(arguments)
    errors = _checkArgs(expects, arguments)
    if errors:
        return 200, _toolError(mid, '结果不符合要求，请按字段改后重交：'
                               + json.dumps(errors, ensure_ascii=False))
    rid = uuid.uuid4().hex
    record = {'rid': rid, 'sid': sid, 'expects': expects,
              'kimiSessionId': session.kimi_session_id or '',
              'result': arguments, 'at': nowMs()}
    try:
        with open(os.path.join(data_dir, 'workers', sid + '.result.json'),
                  'w', encoding='utf-8') as f:
            json.dump(record, f, ensure_ascii=False)
    except OSError:
        pass        # 落盘失败不拦提交：ring + SSE 是主路径
    session.ring.append({'type': 'result', 'rid': rid,
                         'expects': expects, 'result': arguments})
    session.last_active = nowMs()
    return 200, _result(mid, {
        'content': [{'type': 'text',
                     'text': '结果已提交到本机节点（%s），经会话流回传中枢'
                             % rid[:8]}],
        'structuredContent': {'ok': True, 'rid': rid}})
