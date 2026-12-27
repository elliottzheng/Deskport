# -*- coding: utf-8 -*-
"""唤醒兜底（M7：反馈 6a312676）：paused 任务发消息唤醒反而 failed
（error=远端会话正在执行）。

路径：deliverMessage → runner._resumeWithMessage → _sessionThread(resume)。
节点上还挂着上一轮的残留回合（web 重启/线程猝停后 node 侧 kimi 继续跑）时，
唤醒后的第一个 prompt 被节点 409 打回（「会话正在执行，请稍候」），撞忙重投
耗尽后任务直接 failed、唤醒消息只留在事件流里——主控既投不进去也拿不回原文。

两段修：
  1. prelude：唤醒前先问执行端旧回合是否还在跑（客户端暴露 sessionRunning()
     即查；RemoteAcpClient 有，KimiAcp/FederationTaskClient 没有就不查）。
     在跑 → 打断它并有界等待（残留回合是平台已判 paused 的孤儿工作，续聊
     消息优先），随后 drain + 投递，唤醒成功；
  2. busy 失败不烧消息：prompt 仍撞忙 → 唤醒消息回持久化队列 + 一条可操作
     的 status 事件，任务照常 failed（原文错误不掩盖），重新发消息唤醒时会
     先投递队列里的它。
"""
import time
import uuid

from modules import tasks_store as store

# 取消残留回合后的有界等待（秒）。必须短于 runner 的唤醒看门狗
# RESUME_WATCHDOG_SEC=90，否则等待中就被打回 paused
RESUME_BUSY_WAIT_SEC = 60
# busy 类错误特征（agent_busy 的重试耗尽文案 / 节点 409 原文）
BUSY_MARKS = ('会话正在执行', '持续繁忙', '远端派活失败(409)')


def isBusyError(err):
    text = str(err or '')
    return any(mark in text for mark in BUSY_MARKS)


def _sessionRunning(client):
    probe = getattr(client, 'sessionRunning', None)
    if not callable(probe):
        return None
    try:
        return bool(probe())
    except Exception:
        return None


def prelude(task, client):
    """唤醒前清场：执行端报告旧回合仍在跑 → 打断并等它结束（有界）。"""
    if _sessionRunning(client) is not True:
        return
    store.repo.append_event(
        task, 'status',
        text='节点上一轮仍在执行，先打断残留回合再投递这条消息')
    try:
        client.cancel()
    except Exception:
        pass
    deadline = time.monotonic() + RESUME_BUSY_WAIT_SEC
    while time.monotonic() < deadline:
        time.sleep(1)
        if _sessionRunning(client) is not True:
            return
    store.repo.append_event(
        task, 'status',
        text='残留回合 %d 秒未结束（已取消仍未停）：仍尝试投递'
        % RESUME_BUSY_WAIT_SEC)


def wakeSession(task, client, firstMessage, promptOnce, drain):
    """唤醒路径的首轮投递（_sessionThread resume 分支调用）。

    promptOnce = runner._promptOnce，drain = runner._drainQueuedMessages
    （私有函数以参数传入，不构成跨模块私有接缝）。
    """
    prelude(task, client)
    if not task.get('_resumeSkipDrain'):
        drain(task, client)
    store.repo.append_event(task, 'user', text=firstMessage)
    try:
        ok = promptOnce(task, client, firstMessage)
    except Exception as e:
        if not isBusyError(e):
            raise
        _requeue(task, firstMessage)
        store.repo.append_event(
            task, 'status',
            text='唤醒未成功：%s；消息已保留在队列，重新发消息唤醒时会先投递它'
            % str(e)[:120])
        raise
    if ok:
        store.repo.append_event(task, 'status', text='这轮结束，等你继续')


def _requeue(task, text):
    """唤醒失败时把首条消息放回持久化队列（重启不丢，下次唤醒先投它）。"""
    item = {'id': uuid.uuid4().hex[:12], 'text': text, 'at': store._now(),
            'by': '唤醒重试', 'steer': False}
    with store.repo.lock:
        task.setdefault('messageQueue', []).append(item)
        store.repo.save()
