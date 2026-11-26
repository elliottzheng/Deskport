# -*- coding: utf-8 -*-
"""审批参数保真（M6：反馈 df10ea49 / 3dff6e42）——从 task_permission 拆出
（它要守 400 行预算）。

两块能力：
  1. backfillLateArgs：后到的完整参数补进等待中的 permission_request 事件与
     perm 记账（命令原文不能停在流式残片 "{"——主控看不见被批的命令，
     denyCommands 也失去对齐依据）；已落卡的 tool 事件经回调补（runner 的
     _backfillToolArgs，以参数传入，不构成跨模块私有接缝）；
  2. allowlistHits：allowCommands 实际命中命令段的模式，随审批事件落卡，
     让主管观测漏斗生没生效（白名单命中却挂起 = 被危险规则拦的）。
"""
import re

from modules import sensitive_values, task_events
from modules import tasks_store as store


def completeArgs(value):
    """参数是否已完整：对象，或解析得出来的 JSON 文本（parseArgs 口径）。

    task_permission 在模块级引用本模块（allowlistHits），这里只能函数内
    延迟导入，避免加载环。
    """
    from modules import task_permission
    if isinstance(value, (dict, list)):
        return True
    return isinstance(value, str) and task_permission.parseArgs(value) is not None


def allowlistHits(policy, args):
    """allowCommands 里实际命中命令段的模式（M6 可观测，反馈 3dff6e42）。

    审批请求事件带上它，主管能看出漏斗生没生效：白名单命中却仍挂起 = 被
    危险模式/敏感文件规则拦的（看 rule）；一个都没中 = 白名单没覆盖这条
    命令。口径与 evaluate 一致（剥引号/heredoc 后按段匹配），不按原文裸
    匹配；无 policy、非命令工具、heredoc 不闭合时返回空表。
    """
    patterns = [p for p in (policy or {}).get('allowCommands') or [] if p]
    if not patterns:
        return []
    cmd = args.get('command') if isinstance(args, dict) \
        else (args if isinstance(args, str) else '')
    if not cmd.strip():
        return []
    from modules import task_policy, task_policy_pipe
    cmdNoHeredoc = task_policy_pipe.stripHeredocs(cmd)
    if cmdNoHeredoc is None:
        return []
    stripped = task_policy.STRIP_DQ.sub('', task_policy.STRIP_SQ.sub('', cmdNoHeredoc))
    segments = [s for s, _ in task_policy_pipe.splitSegments(stripped)]
    return [p for p in patterns if any(re.search(p, seg) for seg in segments)]


def backfillLateArgs(task, callId, argsText, backfillTool=None):
    """后到的完整参数同时补两处（M6，反馈 df10ea49）：已落卡的 tool 事件
    （回调 backfillTool = runner._backfillToolArgs）与等待中的
    permission_request 事件 + perm 记账——审批事件里的命令原文不能停在残片
    "{"（主控看不见被批的命令，denyCommands 也失去对齐依据）。

    只补完整的参数（解析不成 JSON 的半截文本不补，同 _needsBackfill 口径）；
    jsonl 追加不带 seq 的 tool_args_patch 补丁行，重启回填与 /event/<seq>
    按 targetSeq 还原（与 tool 事件同一机制）。
    """
    if backfillTool is not None:
        backfillTool(task, callId, argsText)
    if not callId or not argsText or not completeArgs(argsText):
        return
    text = sensitive_values.redactText(argsText)
    text, flag = task_events.truncateEvent('tool', text)
    # 与审批自带 rawInput 的形状一致：解析得出来就落对象，否则落文本
    from modules import task_permission
    value = task_permission.parseArgs(text)
    if value is None:
        value = text
    with store.repo.lock:
        target = None
        for event in reversed(task.get('events') or []):
            if event.get('type') != 'permission_request' \
                    or event.get('callId') != callId:
                continue
            if completeArgs(event.get('args')):
                return
            target = event
            break
        agent = store.repo.agentOf(task.get('id') or '')
        perm = (agent.get('perm') or {}) if agent else {}
        if perm.get('callId') == callId and not completeArgs(perm.get('args')):
            perm['args'] = value
        if target is None:
            return
        target['args'] = value
        target['truncated'] = flag
        store.repo.log_write(task, {'type': 'tool_args_patch',
                                    'targetSeq': target.get('seq'),
                                    'args': value, 'truncated': flag,
                                    'at': store._now()})
