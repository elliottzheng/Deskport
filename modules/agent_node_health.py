# -*- coding: utf-8 -*-
"""节点健康缓存的时间戳与在线判定。"""
import time

from modules import node_path

NODE_ONLINE_SECONDS = 180


def seenEntry(data):
    entry = node_path.platformEntry(data)
    entry['lastSeen'] = int(time.time())
    return entry


def nodeHealth(name, cacheKey):
    info = cacheKey(name)
    lastSeen = int(info.get('lastSeen') or 0)
    online = bool(lastSeen and time.time() - lastSeen <= NODE_ONLINE_SECONDS)
    return lastSeen, online


def resolveModels(entry, cached):
    declaredModels = list(entry.get('models') or [])
    declaredDefault = str(entry.get('model') or entry.get('defaultModel')
                          or entry.get('default') or '')
    if declaredModels:
        return declaredModels, declaredDefault or str(cached.get('default') or '')
    if declaredDefault:
        return list(cached.get('models') or []), declaredDefault
    if cached.get('models') or cached.get('default'):
        return list(cached.get('models') or []), str(cached.get('default') or '')
    return [], ''
