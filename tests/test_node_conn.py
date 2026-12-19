# -*- coding: utf-8 -*-
"""node_conn：连接类错误判定与退避重试（反馈 449f673a）。

覆盖 isConnError 分流、requestWithRetry 的次数/退避/redial 语义，以及
agent_nodes.nodeRequest 的委托接线（连接被掐不再只立即重试一次）。
"""
import http.client
import socket
import time
import urllib.error

import pytest

from modules import node_conn


def _urlopen10053():
    return urllib.error.URLError(
        socket.error(10053, '你的主机中的软件中止了一个已建立的连接。'))


# ---------------------------------------------------------------- isConnError

def test_is_conn_error_classifies_transient_family():
    assert node_conn.isConnError(_urlopen10053())
    assert node_conn.isConnError(
        urllib.error.URLError(socket.error(10054, 'reset')))
    assert node_conn.isConnError(
        urllib.error.URLError(socket.error(10061, 'refused')))
    assert node_conn.isConnError(http.client.RemoteDisconnected('closed'))
    assert node_conn.isConnError(ConnectionResetError('reset'))
    assert node_conn.isConnError(BrokenPipeError('pipe'))


def test_is_conn_error_excludes_timeout_and_protocol():
    assert not node_conn.isConnError(socket.timeout('timed out'))
    assert not node_conn.isConnError(
        urllib.error.URLError('timed out'))
    assert not node_conn.isConnError(ValueError('bad json'))


# ---------------------------------------------------------------- 重试语义

def test_retry_recovers_after_transient_conn_errors(monkeypatch):
    sleeps = []
    monkeypatch.setattr(node_conn.time, 'sleep', sleeps.append)
    calls = {'n': 0}

    def once():
        calls['n'] += 1
        if calls['n'] < 3:
            raise _urlopen10053()
        return 200, {'ok': True}

    redials = {'n': 0}
    out = node_conn.requestWithRetry(once, lambda: redials.update(
        n=redials['n'] + 1), 'POST', '/api/sessions')
    assert out == (200, {'ok': True})
    assert calls['n'] == 3 and redials['n'] == 2   # redial 只跟在失败后
    assert sleeps == [1, 2]


def test_retry_gives_up_after_max_conn_attempts(monkeypatch):
    monkeypatch.setattr(node_conn.time, 'sleep', lambda s: None)
    calls = {'n': 0}

    def once():
        calls['n'] += 1
        raise _urlopen10053()

    with pytest.raises(urllib.error.URLError):
        node_conn.requestWithRetry(once, lambda: None, 'GET', '/x')
    assert calls['n'] == node_conn.CONN_ATTEMPTS


def test_non_conn_transport_error_keeps_single_retry(monkeypatch):
    monkeypatch.setattr(node_conn.time, 'sleep',
                        lambda s: pytest.fail('非连接类错误不退避'))
    calls = {'n': 0}

    def once():
        calls['n'] += 1
        raise socket.timeout('node 卡死')

    with pytest.raises(socket.timeout):
        node_conn.requestWithRetry(once, lambda: None, 'GET', '/x')
    assert calls['n'] == 2


# ---------------------------------------------------------------- 委托接线

def test_nodeRequest_delegates_to_conn_retry(monkeypatch):
    from modules import agent_nodes
    seen = {}

    def fakeRetry(once, redial, method, path, attempts=3):
        seen['attempts'] = attempts
        return once()

    monkeypatch.setattr(node_conn, 'requestWithRetry', fakeRetry)
    monkeypatch.setattr(agent_nodes, '_nodeRequestOnce',
                        lambda node, m, p, payload, timeout: (200, {'x': 1}))
    status, data = agent_nodes.nodeRequest({'url': 'http://n'}, 'GET', '/y')
    assert (status, data) == (200, {'x': 1})
    assert seen['attempts'] == node_conn.CONN_ATTEMPTS


def test_nodeRequest_without_retry_has_total_time_budget(monkeypatch):
    from modules import agent_nodes
    calls = []

    def slowRequest(*args):
        calls.append(args)
        time.sleep(0.08)
        return 200, {'ok': True}

    monkeypatch.setattr(agent_nodes, '_nodeRequestOnce', slowRequest)
    monkeypatch.setattr(node_conn, 'requestWithRetry',
                        lambda *a, **k: pytest.fail('retry=False 不应进入重试封装'))
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        agent_nodes.nodeRequest({'url': 'http://n'}, 'GET', '/health',
                                timeout=0.01, retry=False)
    assert time.monotonic() - started < 0.06
    assert len(calls) == 1
