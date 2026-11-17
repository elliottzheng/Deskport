// 终端共享常量与状态文案（term-client / session-ui / controls 共用）
var TermEnv = (function () {
    'use strict';
    var PING_INTERVAL = 15000;
    var RECONNECT_BASE = 1000;
    var RECONNECT_MAX = 30000;
    var ACTIVE_SESSION_KEY = 'activeSessionId';
var DEVICE_REPLY = /^(?:\x1b\[[?>]?[0-9;]*c|\x1b\[[0-9;]*n|\x1b\][0-9]+;[^\x07\x1b]*(?:\x07|\x1b\\)|\x1bP[^\x1b]*\x1b\\|\x1b\[[?>]?[0-9;]*\$y)$/;

    function stateText(s) {
        if (s.attachedElsewhere && (s.state === 'detached' || s.state === 'connecting')) {
            return '使用中';   // 会话正被其他窗口/设备使用
        }
        switch (s.state) {
            case 'connecting': return '连接中';
            case 'connected': return '已连接';
            case 'reconnecting': return '重连中 ' + (s.retryCount || 0);
            case 'detached': return '已断开';
            case 'ended': return '已退出';
            default: return s.state || '-';
        }
    }

    // 熔断脱离时写给终端的一整段序列: 先把洪水染花的终端恢复可读, 再写提示行。
    // 洪水输出(失控进程/二进制转储)会把终端改坏, 而断连不会让这些自愈:
    //   OSC 10/11 改调色板 —— viewport 底色能被设成白色(整段白屏),
    //       term.reset() 都不还原它, 只有 OSC 110/111 能拉回主题色;
    //   SGR 48 单元格底色 —— 洪水字符背着白格子, 提示行也跟着发光;
    //   DECAWM 关掉自动换行(?7l) —— 提示行不换行, 直接被行尾裁掉(文字超出);
    //   光标隐藏(?25l)。
    // 顺序即语义: SGR 复位必须排在清屏(ED)前, 清屏才用主题底色填而不是继承
    // 洪水设的白底; ED 2J/3J 把洪水垃圾与白格子一起清掉(服务端回放缓冲仍在,
    // 重新附着可取回), 光标归位后写提示行。
    // 调用方必须用 term.write() 入队: 这样恢复序列排在尚未冲刷的洪水数据
    // 之后生效, 提示行不会被埋掉——同步的 reset()/clear() 会被后面的冲刷冲掉。
    function detachRestore() {
        return '\x1b[0m'                 // SGR 复位: 后续 ED 用主题底色填充
            + '\x1b]110\x07'             // OSC 110: 前景回主题色
            + '\x1b]111\x07'             // OSC 111: 背景回主题色(治整段白屏)
            + '\x1b[?7h'                 // DECAWM: 恢复自动换行(治文字不换行)
            + '\x1b[?25h'                // 光标显示
            + '\x1b[2J\x1b[3J\x1b[H'     // 清屏 + 清回滚 + 光标归位
            + '\x1b[33m[该会话输出速率过大，已自动脱离。'
            + '点击侧栏会话可重新附着]\x1b[0m\r\n';
    }
    return {
        PING_INTERVAL: PING_INTERVAL, RECONNECT_BASE: RECONNECT_BASE,
        RECONNECT_MAX: RECONNECT_MAX, ACTIVE_SESSION_KEY: ACTIVE_SESSION_KEY,
        DEVICE_REPLY: DEVICE_REPLY, stateText: stateText, detachRestore: detachRestore,
    };
})();
if (typeof window !== 'undefined') { window.TermEnv = TermEnv; }
if (typeof module !== 'undefined' && module.exports) { module.exports = TermEnv; }
