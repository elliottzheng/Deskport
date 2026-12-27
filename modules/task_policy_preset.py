# -*- coding: utf-8 -*-
"""P2 default + 安全白名单模板：项目级只读/项目内写预设，压降 auto 占比。

设计原则：
- 新任务缺省 mode=default（可由 config.taskDefaultMode 或项目配置覆盖）；
- mode=default 且未显式禁用白名单（policyPreset!='none'）时，自动合并安全白名单：
  * allowPaths 纳入项目/任务目录 cwd 与项目配置目录（项目内写放行，越界仍 ask）；
  * readonlyRoots 纳入项目/任务目录 cwd（边界内只读命令放行，越界/敏感文件仍 ask）；
  * allowCommands 纳入常见只读与测试/构建命令（仍受 task_policy 前置危险检查与 deny 约束）；
  * hardDenyCommands / denyCommands 与只读续接轮 resumeGuard=readonly 永远不被白名单覆盖。
"""
import copy
import os

import config

SAFE_PRESET_NAME = 'safe-default'

# 内置安全白名单命令（每条均仍须通过 task_policy 前置危险检查：命令替换/敏感路径/env-dump/
# kill-by-name/越界重定向/denyCommands/hardDenyCommands/resumeGuard=readonly）
BUILTIN_SAFE_COMMANDS = [
    r'^git\s+(status|diff|log|branch|show|rev-parse)\b',
    r'^(pytest|(python3?|py)\s+(-m\s+)?(pytest|unittest))\b',
    r'^uv\s+run\s+(pytest|python\s+tools/check_)',
    r'^(npm|pnpm|yarn)\s+(test|run\s+(test|lint|build|check))\b',
    r'^(pwd|whoami|ls|dir|cat|head|tail|wc|rg|grep|find)\b',
]

# 内置硬拒绝命令（不可被白名单覆盖，直接返回 deny）
BUILTIN_HARD_DENY = [
    r'\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(?:\s|$)',
    r'\bformat\s+[a-zA-Z]:',
]

# 内置高危询问命令（不可被白名单覆盖，仍须人工审批）
BUILTIN_DENY_COMMANDS = [
    r'\bgit\s+push\b',
    r'\bgit\s+reset\s+--hard\b',
]

BUILTIN_PRESETS = {
    SAFE_PRESET_NAME: {
        'description': '默认安全白名单：项目内读写与常见只读/测试命令自动放行，越界审批、高危与硬拒绝不可绕过',
        'allowCommands': list(BUILTIN_SAFE_COMMANDS),
        'allowPaths': [],
        'readonlyRoots': [],
        'denyCommands': list(BUILTIN_DENY_COMMANDS),
        'hardDenyCommands': list(BUILTIN_HARD_DENY),
        'default': 'ask',
    },
}


def _dedupe(items):
    out = []
    for item in items or []:
        text = str(item or '').strip()
        if text and text not in out:
            out.append(text)
    return out


def safeWhitelistEnabled():
    return config.load().get('taskSafeWhitelistEnabled', True) is not False


def _matchProjectConfig(project_id='', cwd=''):
    raw = config.load().get('projectPolicies')
    if not isinstance(raw, dict):
        return {}
    pid = str(project_id or '').strip()
    if pid and isinstance(raw.get(pid), dict):
        return dict(raw[pid])
    norm_cwd = os.path.normpath(str(cwd or '').replace('/', '\\')).lower() if cwd else ''
    if not norm_cwd:
        return {}
    best = {}
    best_len = -1
    for key, val in raw.items():
        if not isinstance(val, dict):
            continue
        k = os.path.normpath(str(key).replace('/', '\\')).lower().rstrip('\\')
        if k and (norm_cwd == k or norm_cwd.startswith(k + '\\')) and len(k) > best_len:
            best = dict(val)
            best_len = len(k)
    return best


def defaultMode(project_id='', cwd=''):
    """新任务未显式传 mode 时的缺省模式：P2 起默认为 default（可配置）。"""
    proj = _matchProjectConfig(project_id, cwd)
    pm = str(proj.get('mode') or '').strip().lower()
    if pm in ('default', 'auto', 'plan', 'yolo'):
        return pm
    cm = str(config.load().get('taskDefaultMode') or 'default').strip().lower()
    return cm if cm in ('default', 'auto', 'plan', 'yolo') else 'default'


def getPreset(name=SAFE_PRESET_NAME):
    """获取合并后的命名预设（内置 + config.taskPolicyPresets 覆盖）。"""
    key = str(name or SAFE_PRESET_NAME).strip() or SAFE_PRESET_NAME
    custom_map = config.load().get('taskPolicyPresets')
    if isinstance(custom_map, dict) and isinstance(custom_map.get(key), dict):
        base = copy.deepcopy(BUILTIN_PRESETS.get(key) or BUILTIN_PRESETS[SAFE_PRESET_NAME])
        c = custom_map[key]
        for field in ('allowCommands', 'allowPaths', 'readonlyRoots',
                      'denyCommands', 'hardDenyCommands'):
            if isinstance(c.get(field), list):
                base[field] = _dedupe(c[field])
        if c.get('default') in ('ask', 'allow', 'deny'):
            base['default'] = c['default']
        if c.get('description'):
            base['description'] = str(c['description'])[:200]
        return base
    return copy.deepcopy(BUILTIN_PRESETS.get(key) or BUILTIN_PRESETS[SAFE_PRESET_NAME])


def resolvePolicy(validated_policy, mode, cwd='', project_id='', preset_name=None):
    """在 mode=default 下合并项目级安全白名单模板。

    - mode != 'default' 或 preset_name == 'none' 或全局关闭时原样返回；
    - 合并后的 allowPaths / readonlyRoots 自动纳入有效 cwd；
    - hardDenyCommands / denyCommands 与已有 resumeGuard 完整保留，不被白名单覆盖。
    """
    pol = dict(validated_policy or {})
    if str(mode or '').lower() != 'default':
        return pol
    if preset_name == 'none' or not safeWhitelistEnabled():
        return pol
    proj = _matchProjectConfig(project_id, cwd)
    chosen = str(preset_name or proj.get('preset') or SAFE_PRESET_NAME).strip()
    if chosen == 'none':
        return pol
    preset = getPreset(chosen)
    cwd_clean = str(cwd or '').strip()
    base_paths = [cwd_clean] if cwd_clean else []
    pol['allowPaths'] = _dedupe(
        base_paths + list(preset.get('allowPaths') or [])
        + list(proj.get('allowPaths') or [])
        + list(pol.get('allowPaths') or [])
    )[:20]
    pol['readonlyRoots'] = _dedupe(
        base_paths + list(preset.get('readonlyRoots') or [])
        + list(proj.get('readonlyRoots') or [])
        + list(pol.get('readonlyRoots') or [])
    )[:20]
    pol['allowCommands'] = _dedupe(
        list(preset.get('allowCommands') or [])
        + list(proj.get('allowCommands') or [])
        + list(pol.get('allowCommands') or [])
    )[:30]
    pol['denyCommands'] = _dedupe(
        list(preset.get('denyCommands') or [])
        + list(proj.get('denyCommands') or [])
        + list(pol.get('denyCommands') or [])
    )[:30]
    pol['hardDenyCommands'] = _dedupe(
        list(preset.get('hardDenyCommands') or [])
        + list(proj.get('hardDenyCommands') or [])
        + list(pol.get('hardDenyCommands') or [])
    )[:30]
    pol.setdefault('default', preset.get('default') or 'ask')
    pol.setdefault('timeoutSec', None)
    pol.setdefault('allowBackground', False)
    pol['preset'] = chosen
    return pol


def listPresets():
    """供 API/CLI 查询当前可用安全白名单模板与项目配置。"""
    cfg = config.load()
    names = list(BUILTIN_PRESETS.keys())
    custom = cfg.get('taskPolicyPresets')
    if isinstance(custom, dict):
        for k in custom:
            if k not in names:
                names.append(k)
    presets = {n: getPreset(n) for n in names}
    proj = cfg.get('projectPolicies')
    return {
        'defaultMode': defaultMode(),
        'safeWhitelistEnabled': safeWhitelistEnabled(),
        'defaultPreset': SAFE_PRESET_NAME,
        'presets': presets,
        'projectPolicies': proj if isinstance(proj, dict) else {},
    }
