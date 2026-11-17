// 熔断脱离时的终端恢复序列单测（批次 TM，反馈 cc341ebc）。
// 背景: 洪水输出(失控进程/二进制转储)会把终端染花——OSC 10/11 改调色板
// (viewport 底色变白=整段白屏, reset() 都救不回来)、SGR 单元格白底、
// DECAWM 关换行(?7l=文字不换行被裁)、光标隐藏; 断连不会自愈。
// detachRestore() 是这一整段恢复+提示行的唯一来源, 顺序即语义。
// 跑法：node --test tests/js/（check_frontend 门禁含这一步）
import { test } from 'node:test';
import assert from 'node:assert/strict';
import env from '../../frontend/assets/js/term-client-env.js';

const { detachRestore } = env;
const ESC = '\x1b';
const BEL = '\x07';

test('detachRestore: 调色板复位(OSC 110/111)排在清屏前', () => {
    const seq = detachRestore();
    const sgrReset = seq.indexOf(ESC + '[0m');
    const oscFg = seq.indexOf(ESC + ']110' + BEL);
    const oscBg = seq.indexOf(ESC + ']111' + BEL);
    const clearScreen = seq.indexOf(ESC + '[2J');
    assert.ok(sgrReset >= 0 && oscFg >= 0 && oscBg >= 0, '缺少调色板复位序列');
    assert.ok(sgrReset < clearScreen, 'SGR 复位必须先于清屏, 否则 ED 继承洪水设的白底');
    assert.ok(oscBg < clearScreen, 'OSC 111(背景回主题色)必须先于清屏');
});

test('detachRestore: 恢复 DECAWM 换行与光标可见', () => {
    const seq = detachRestore();
    assert.ok(seq.includes(ESC + '[?7h'), '缺少 DECAWM 开(自动换行)');
    assert.ok(seq.includes(ESC + '[?25h'), '缺少光标显示');
    assert.ok(!seq.includes(ESC + '[?7l') && !seq.includes(ESC + '[?25l'), '不能带关闭序列');
});

test('detachRestore: 清屏+清回滚+归位, 再写黄色提示行', () => {
    const seq = detachRestore();
    assert.ok(seq.includes(ESC + '[2J'), '缺少清屏');
    assert.ok(seq.includes(ESC + '[3J'), '缺少清回滚(洪水垃圾/白格子)');
    assert.ok(seq.includes(ESC + '[H'), '缺少光标归位');
    assert.ok(seq.indexOf(ESC + '[2J') < seq.indexOf(ESC + '[33m'), '提示行必须排在清屏之后');
    assert.ok(seq.includes('[该会话输出速率过大，已自动脱离。点击侧栏会话可重新附着]'));
    assert.ok(seq.includes(ESC + '[33m'), '提示行用黄色前景');
    assert.ok(seq.endsWith(ESC + '[0m\r\n'), '提示行以属性复位+换行收尾');
});

test('detachRestore: 不含 reset()/clear() 才能覆盖的同步 API 语义', () => {
    // 回归护栏: 恢复必须是纯入队序列——调用方 term.write() 后它排在未冲刷的
    // 洪水数据之后生效; 若改回同步 reset()/clear(), 会被后续冲刷冲掉
    const seq = detachRestore();
    assert.equal(typeof seq, 'string');
    assert.ok(seq.length > 0 && seq.length < 200, '序列应短小, 只做状态恢复');
    assert.ok(!/\x1b\[8;/.test(seq), '不得试图用输出序列改终端尺寸');
});
