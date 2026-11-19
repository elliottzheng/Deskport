# -*- coding: utf-8 -*-
"""部署门禁：update-summary.json 缺失或格式不对 → deploy 直接失败。

用法: python tools/check_update_summary.py [path]
规则在 modules/update_notes.validate —— 摘要必须回答三件事：
缺什么（title/summary/changes）、多急（urgency）、断什么（restart）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from modules.update_notes import validate  # noqa: E402


def main(argv):
    path = argv[1] if len(argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'update-summary.json')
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
    print('update summary OK: [%s] %s' % (summary.get('urgency'),
                                          summary.get('title')))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
