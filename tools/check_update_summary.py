# -*- coding: utf-8 -*-
"""部署门禁：update-summary.json 缺失或格式不对 → deploy 直接失败。

用法: python tools/check_update_summary.py [path] [expected-build]
规则在 modules/update_notes.validate —— 摘要必须回答三件事：
缺什么（title/summary/changes）、多急（urgency）、断什么（restart）。
build 省略/空值兼容旧格式但明确报告；传入 expected-build 时必须一致。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from modules.update_notes import validate  # noqa: E402


def main(argv, expectedBuild=None):
    path = argv[1] if len(argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'update-summary.json')
    expected = expectedBuild if expectedBuild is not None else (argv[2] if len(argv) > 2 else None)
    if not os.path.isfile(path):
        print('update-summary.json 不存在: %s' % path)
        print('没有更新摘要不许部署——写清楚这次更新缺什么、多急、断什么。')
        return 1
    try:
        with open(path, encoding='utf-8') as f:
            summary = json.load(f)
    except (OSError, ValueError) as exc:
        print('update-summary.json 解析失败: %s' % exc)
        return 1
    err = validate(summary)
    if err:
        print('更新摘要无效: %s' % err)
        return 1
    bound = str(summary.get('build') or '').strip()
    if expected is not None and bound != str(expected).strip():
        print('更新摘要 build 不匹配: 摘要=%s 目标=%s'
              % (bound or '未绑定', str(expected).strip() or '未绑定'))
        return 1
    print('update summary OK: [%s] %s' % (summary.get('urgency'),
                                          summary.get('title')))
    if bound:
        print('build: %s' % bound)
    else:
        print('未绑定 build（兼容旧格式；部署时将写入目标构建号）')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
