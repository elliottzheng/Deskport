# -*- coding: utf-8 -*-
"""/wait 已覆盖 pending 的阻塞与唤醒回归。"""
from test_tasks_api import H, create, env, store  # noqa: F401


def test_wait_covered_pending_blocks_until_timeout(env):
    import time as _time
    tid = create(env, {'prompt': 'x'}).get_json()['task']['id']
    with env.repo.lock:
        task = env.repo.get(tid)
        task['pendingPermission'] = 'req-covered'
        env.repo.setAgent(tid, {'perm': {'requestId': 'req-covered',
                                         'callId': 'c1', 'title': 'Bash',
                                         'args': {}, 'options': []}})
        store.repo.append_event(task, 'permission_request', requestId='req-covered',
                                callId='c1', name='Bash', args={}, options=[])
        pendingSeq = task['seq']
    started = _time.monotonic()
    body = env.client.get('/api/tasks/%s/wait?after=%d&timeout=1' % (tid, pendingSeq),
                          headers=H).get_json()
    elapsed = _time.monotonic() - started
    assert elapsed >= 0.8, elapsed
    assert body['status'] == 'permission'
    assert body['pending']['requestId'] == 'req-covered'
    assert body['lastSeq'] == pendingSeq


def test_wait_covered_pending_wakes_on_pending_change(env):
    import threading as _th
    import time as _time
    tid = create(env, {'prompt': 'x'}).get_json()['task']['id']
    with env.repo.lock:
        task = env.repo.get(tid)
        task['pendingPermission'] = 'req-old'
        env.repo.setAgent(tid, {'perm': {'requestId': 'req-old', 'title': 'Bash',
                                         'args': {}, 'options': []}})
        store.repo.append_event(task, 'permission_request', requestId='req-old',
                                name='Bash', args={}, options=[])
        pendingSeq = task['seq']

    def changePending():
        _time.sleep(0.3)
        with env.repo.lock:
            task['pendingPermission'] = 'req-new'
            env.repo.setAgent(tid, {'perm': {'requestId': 'req-new', 'title': 'Edit',
                                             'args': {}, 'options': []}})
            store.repo.append_event(task, 'permission_request', requestId='req-new',
                                    name='Edit', args={}, options=[])
    _th.Thread(target=changePending, daemon=True).start()
    started = _time.monotonic()
    body = env.client.get('/api/tasks/%s/wait?after=%d&timeout=3' % (tid, pendingSeq),
                          headers=H).get_json()
    elapsed = _time.monotonic() - started
    assert elapsed < 2, elapsed
    assert body['status'] == 'permission'
    assert body['pending']['requestId'] == 'req-new'
