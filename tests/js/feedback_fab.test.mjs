// FAB 落位/避让的纯函数单测（批次 fab-avoid）：防自激的 class 差集判定与
// 突变过滤。跑法：node --test tests/js/（check_frontend 门禁含这一步）
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fab from '../../frontend/assets/js/feedback-fab.js';

const { classDeltaIsSelf, mutationMatters } = fab;

test('classDeltaIsSelf: 只动 fb-* 自管 class = 真（观察者不重排，防自激）', () => {
    assert.equal(classDeltaIsSelf('term-focus', 'term-focus fb-raise'), true);
    assert.equal(classDeltaIsSelf('term-focus fb-lift1', 'term-focus'), true);
    assert.equal(classDeltaIsSelf('', 'fb-open fb-scroll'), true);
    assert.equal(classDeltaIsSelf('fb-hide', ''), true);
});

test('classDeltaIsSelf: 混进非 fb-* class = 假（必须重排）', () => {
    assert.equal(classDeltaIsSelf('term-focus', 'term-focus fb-raise keys-open'), false);
    assert.equal(classDeltaIsSelf('sel-on', 'sel-off'), false);
    assert.equal(classDeltaIsSelf(null, 'fb-raise'), true);   // 无旧值：纯新增 fb-*
});

// 语义保真的替身：names 里的类名/标签名都算元素"有"，:not(.hidden) 真判——
// 早期 fake 剥掉伪类，导致「过滤器用 :not(.hidden) 会漏掉收起事件」这个真 bug 测不出来
function fakeEl(sel) {
    const names = sel.split(/\s+/);
    return { nodeType: 1, matches: s => s.split(',').some(x => {
        const m = x.trim().match(/^([.#]?[\w-]+)(?::not\(\.([\w-]+)\)|:not\(\[([\w-]+)\]\))?$/);
        if (!m) { return false; }
        const base = m[1].replace(/^[.#]/, '');
        if (!names.includes(base)) { return false; }
        if (m[2] && names.includes(m[2])) { return false; }
        return true;
    }) };
}

test('mutationMatters: body 自管 class 变化不重要', () => {
    const body = { nodeType: 1, className: 'embed fb-raise' };
    const doc = { body };
    assert.equal(mutationMatters(
        { target: body, attributeName: 'class', oldValue: 'embed' }, doc), false);
    assert.equal(mutationMatters(
        { target: body, attributeName: 'hidden' }, doc), true);
});

test('mutationMatters: 障碍与可交互元素的 class/hidden 变化要重排', () => {
    const doc = { body: { nodeType: 1 } };
    // #control-keys 开合（终端虚拟键）：出现与消失都要重排。观察过滤器必须用
    // 基础选择器——用 :not(.hidden) 的话，元素带上 hidden 反而不匹配，收起被漏掉
    assert.equal(mutationMatters(
        { target: fakeEl('control-keys'), attributeName: 'class' }, doc), true);
    assert.equal(mutationMatters(
        { target: fakeEl('control-keys hidden'), attributeName: 'class' }, doc), true);
    // #scroll-bottom 现身（终端回到底部钮——xterm 内部滚动，无 window 事件）
    assert.equal(mutationMatters(
        { target: fakeEl('button scroll-bottom'), attributeName: 'hidden' }, doc), true);
    // 文件页多选工具条
    assert.equal(mutationMatters(
        { target: fakeEl('bottombar'), attributeName: 'hidden' }, doc), true);
});

test('mutationMatters: 无关元素的变化不过滤掉重排', () => {
    const doc = { body: { nodeType: 1 } };
    assert.equal(mutationMatters(
        { target: fakeEl('file-row is-on'), attributeName: 'class' }, doc), false);
    assert.equal(mutationMatters(
        { target: { nodeType: 3 }, attributeName: 'class' }, doc), false);   // 文本节点
});
