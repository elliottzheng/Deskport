# -*- coding: utf-8 -*-
"""node HTTP 传输层：连接类错误判定与退避重试（反馈 449f673a）。

hub 重启窗口/隧道抖动会把到节点的连接掐断：WinError 10053（软件中止了
已建立的连接）/10054/10061、RemoteDisconnected、BadStatusLine 等。这类
错误是瞬时的一一请求没到达节点时重发无害；到达了但响应丢失时节点端
409 兜底（create/prompt 都走它）。

旧行为只立即重试一次：连接仍死（重启窗口能死好几秒）就把任务判
failed——2026-11-30 任务 fab6d1d102d5 续接后第 25 秒被 10053 打断，
白死一轮还多耗一次会话装载。纯超时不在此列（节点真卡住，重试只会
拖长），保持一次重试。
"""
import http.client
import logging
import time

import paramiko

log = logging.getLogger('node-conn')

TRANSPORT_ERRORS = (OSError, EOFError, http.client.HTTPException,
                    paramiko.SSHException)

_CONN_MARKERS = ('10053', '10054', '10061',
                 'Connection aborted', 'Connection reset',
                 'Connection refused', 'Remote end closed',
                 'Broken pipe', '软件中止了一个已建立的连接',
                 '远程主机强迫关闭', '由于目标机器积极拒绝')

CONN_ATTEMPTS = 3


def isConnError(exc):
    """连接被掐类（瞬时，重试安全）；纯超时/协议错不判。"""
    if isinstance(exc, (ConnectionAbortedError, ConnectionResetError,
                        ConnectionRefusedError, BrokenPipeError,
                        http.client.RemoteDisconnected,
                        http.client.BadStatusLine)):
        return True
    text = str(exc)
    return any(m in text for m in _CONN_MARKERS)


def requestWithRetry(once, redial, method, path, attempts=CONN_ATTEMPTS):
    """once() 发一次请求；redial() 重建隧道（每次失败后都调）。

    连接类错误退避重试（1s/2s，最多 attempts 次）；其余传输错误保持
    旧的立即重试一次。全部失败原样抛给调用方。
    """
    tried = 0
    while True:
        try:
            return once()
        except TRANSPORT_ERRORS as e:
            redial()
            tried += 1
            conn = isConnError(e)
            if tried >= (attempts if conn else 2):
                raise
            if conn:
                log.info('node 连接被掐，%ds 后第 %d 次重试: %s %s: %s',
                         tried, tried, method, path, e)
                time.sleep(tried)
