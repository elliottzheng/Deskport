// 设置页联邦更新卡片纯函数单测（check_frontend 门禁包含 node --test）。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fed from '../../frontend/assets/js/settings-federation.js';

const {summaryWarning, nodeHealthText, deltaText, pushResultText} = fed;

test('摘要过期警告保留服务端原因，未过期时不显示', () => {
    assert.equal(summaryWarning(false, ''), '');
    assert.equal(summaryWarning(true, '摘要 build 与当前构建不一致'), '摘要 build 与当前构建不一致');
    assert.match(summaryWarning(true, ''), /未绑定当前 build/);
});

test('内部执行点健康摘要缺字段时明确未知', () => {
    assert.equal(nodeHealthText({health: '1 可用 / 1 不可用'}), '1 可用 / 1 不可用');
    assert.equal(nodeHealthText({}), '健康未知');
    assert.equal(nodeHealthText(null), '健康未知');
});

test('代码版本优先的差异文案覆盖同代码、不同代码与旧成员回退', () => {
    const same = {compareBy: 'codeRev', hubCodeRev: 'a'.repeat(40),
                  memberCodeRev: 'a'.repeat(40), codeRevMatch: true,
                  memberBuild: 'old', hubBuild: 'new', buildMatch: false, summaryMatch: true};
    assert.equal(deltaText(null), '版本未知');
    assert.equal(deltaText(same), '同代码（构建戳不同）');
    assert.equal(deltaText({...same, summaryMatch: false}), '同代码（摘要不同）');
    assert.equal(deltaText({...same, buildMatch: true}), '同代码');
    assert.equal(deltaText({...same, memberCodeRev: 'b'.repeat(40), codeRevMatch: false}),
                 '代码版本不同，需更新');
    assert.equal(deltaText({memberBuild: 'old', hubBuild: 'new', buildMatch: false}),
                 '需更新：old → new');
    assert.equal(deltaText({memberBuild: 'new', hubBuild: 'new', buildMatch: true, summaryMatch: false}),
                 '构建一致，摘要不同');
    assert.equal(deltaText({memberBuild: 'new', hubBuild: 'new', buildMatch: true, summaryMatch: true}),
                 '构建与摘要一致');
});

test('逐台结果区分受理、忙时缓应用与失败', () => {
    assert.equal(pushResultText(null), '');
    assert.equal(pushResultText({ok: true, member: {accepted: true}}), '已受理，等它重启…');
    assert.equal(pushResultText({ok: true, member: {deferred: true}}), '已收下，等空闲后应用');
    assert.equal(pushResultText({ok: false, error: 'boom'}), '失败: boom');
    assert.equal(pushResultText({ok: false}), '失败: 未知原因');
});
