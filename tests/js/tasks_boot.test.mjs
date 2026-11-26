// 指挥台启动兜底单测（工作项 F3，反馈 aa98a26f「任务视图在移动端直接全部空白」）。
// 背景：Vue 的 mount 先 textContent="" 清空容器、成功返回后才摘 v-cloak——中途
// 抛错（Vue/mixin 全局缺失、渲染抛错）就是摘不掉 v-cloak 的永久白板，且 iframe
// 里的报错在壳顶层看不到。tasks-boot.js 的 run(boot) 整体 try/catch，失败就地
// 摘 v-cloak 并给出可见报错。这里用 vm 沙箱复现四条启动路径：成功 / mount 抛错
// / Vue 缺失 / mixin 全局缺失，断言白板必然变成可见报错。
// 跑法：node --test tests/js/*.test.mjs（tools/check_frontend.py 门禁含这一步）。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const ROOT = new URL('../../', import.meta.url);
const read = (rel) => readFileSync(new URL(rel, ROOT), 'utf8');

// 页面加载顺序照 tasks.html（mixin 家族在前、tasks-boot/tasks.js 收尾）
const SUPPORT = [
    'frontend/assets/js/settings-leads.js',
    'frontend/assets/js/tasks-leads.js',
    'frontend/assets/js/tasks-result.js',
    'frontend/assets/js/workitems.js',
    'frontend/assets/js/tasks-overview.js',
    'frontend/assets/js/tasks-tree.js',
    'frontend/assets/js/tasks-events.js',
    'frontend/assets/js/tasks-boot.js',
];

function fakeHost() {
    return {
        attrs: new Set(['v-cloak']),
        textContent: '原始模板占位',
        removeAttribute(name) { this.attrs.delete(name); },
        setAttribute(name) { this.attrs.add(name); },
    };
}

// 组一个沙箱：window 指向沙箱本身（页面 JS 靠 window.WPxxx 挂全局），
// document 只需要 getElementById('app')。
function makeSandbox({ vueMissing = false, mountThrows = null } = {}) {
    const host = fakeHost();
    const calls = { mount: 0 };
    const sandbox = {
        document: { getElementById: (id) => (id === 'app' ? host : null) },
        module: { exports: {} },
    };
    sandbox.window = sandbox;
    if (!vueMissing) {
        const app = {
            mixin() { return app; },
            mount(sel) {
                calls.mount += 1;
                if (mountThrows) { throw mountThrows; }
                return app;
            },
        };
        sandbox.Vue = { createApp() { return app; } };
    }
    const ctx = vm.createContext(sandbox);
    return { sandbox, ctx, host, calls };
}

function load(sandbox, rels) {
    for (const rel of rels) {
        vm.runInContext(read(rel), sandbox, { filename: rel });
    }
}

test('启动成功：不碰 host，v-cloak 原样留给 Vue 摘', () => {
    const { sandbox, host, calls } = makeSandbox();
    load(sandbox, SUPPORT.concat(['frontend/assets/js/tasks.js']));
    assert.equal(calls.mount, 1);
    assert.ok(host.attrs.has('v-cloak'), '成功路径不该动 v-cloak');
    assert.equal(host.textContent, '原始模板占位', '成功路径不该改写容器内容');
});

test('mount 抛错（渲染失败）：摘 v-cloak + 可见报错含原始错误信息', () => {
    const { sandbox, host, calls } = makeSandbox({
        mountThrows: new TypeError('Cannot read properties of null'),
    });
    load(sandbox, SUPPORT.concat(['frontend/assets/js/tasks.js']));
    assert.equal(calls.mount, 1, 'mount 被调过一次');
    assert.ok(!host.attrs.has('v-cloak'), '失败必须摘掉 v-cloak，否则容器 display:none 永久白板');
    assert.ok(host.textContent.includes('指挥台没能启动'), '报错要说人话');
    assert.ok(host.textContent.includes('Cannot read properties of null'), '带上原始错误便于定位');
});

test('Vue 没加载出来（脚本 404/网络抖动）：同样摘 v-cloak 报可见错误', () => {
    const { sandbox, host } = makeSandbox({ vueMissing: true });
    load(sandbox, SUPPORT.concat(['frontend/assets/js/tasks.js']));
    assert.ok(!host.attrs.has('v-cloak'));
    assert.ok(host.textContent.includes('指挥台没能启动'));
    assert.match(host.textContent, /Vue|createApp|defined/i);
});

test('mixin 全局缺失（家族脚本有一个没加载出来）：整页不再白板', () => {
    // 只加载 tasks.js，不加载家族脚本：boot 里读 WPTasksOverview 会抛
    const { sandbox, host } = makeSandbox();
    load(sandbox, ['frontend/assets/js/tasks-boot.js', 'frontend/assets/js/tasks.js']);
    assert.ok(!host.attrs.has('v-cloak'));
    assert.ok(host.textContent.includes('指挥台没能启动'));
    assert.match(host.textContent, /WPTasksOverview/);
});

test('fail: 容器不在时安静返回，不二次抛错', () => {
    const { sandbox } = makeSandbox();
    sandbox.document.getElementById = () => null;
    vm.runInContext(read('frontend/assets/js/tasks-boot.js'), sandbox, { filename: 'tasks-boot.js' });
    const out = vm.runInContext('module.exports.fail(new Error("x"))', sandbox);
    assert.equal(out, undefined);
});
