# -*- coding: utf-8 -*-
import urllib.parse


def fetchLocalHealth(member, call):
    status, listing = call(member, 'GET', '/api/tasks/nodes', timeout=30)
    if status != 200:
        return status, {'ok': False, 'error': '成员执行点列表 HTTP %s' % status}
    local = next((n for n in (listing or {}).get('nodes') or []
                  if n.get('kind') == 'local'), None)
    if not local or not local.get('name'):
        return 502, {'ok': False, 'error': '成员未声明 local 执行点'}
    path = '/api/tasks/nodes/%s/health' % urllib.parse.quote(str(local['name']), safe='')
    status, data = call(member, 'GET', path, timeout=30)
    if status != 200:
        return status, {'ok': False, 'error': '成员 local 健康接口 HTTP %s' % status}
    data = dict(data or {})
    data.pop('ok', None)
    data.update(ok=True, kind='federation')
    return 200, data
