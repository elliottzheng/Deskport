// 指挥台移动端（≤640px / ≤900px）结构性不变量（工作项 F3，反馈 aa98a26f
// 「任务视图在移动端直接全部空白了」）。跑法：node --test tests/js/*.test.mjs
// （tools/check_frontend.py 门禁含这一步）。
// 门禁环境无浏览器，只能静态守住 CSS 结构与启动兜底；这些断言保证：
//   1) 手机宽度指挥台单列、列表可见（双列 480px 详情栏只在桌面）；
//   2) 详情打开时列表/详情二选一，不会两块叠着互相遮成「空白」；
//   3) Vue 启动失败永不留下摘不掉 v-cloak 的整页白板（tasks.js try/catch 兜底）。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const read = (rel) => readFileSync(path.join(root, rel), 'utf-8');
const css = read('frontend/assets/css/tasks.css');
const js = read('frontend/assets/js/tasks.js');
const boot = read('frontend/assets/js/tasks-boot.js');

function mediaBlocks(text, prop, value) {
    const blocks = [];
    const re = new RegExp('@media\\s*\\(\\s*' + prop + ':\\s*' + value + 'px\\s*\\)\\s*\\{', 'g');
    let m;
    while ((m = re.exec(text))) {
        let i = m.index + m[0].length;
        let depth = 1;
        while (i < text.length && depth > 0) {
            if (text[i] === '{') depth += 1;
            else if (text[i] === '}') depth -= 1;
            i += 1;
        }
        blocks.push(text.slice(m.index, i));
    }
    return blocks;
}

function ruleBodies(block, selector) {
    const re = new RegExp(selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\s*\\{([^}]*)\\}', 'g');
    const out = [];
    let m;
    while ((m = re.exec(block))) out.push(m[1]);
    return out;
}
function has(block, selector, decl) {
    const bodies = ruleBodies(block, selector);
    assert.ok(bodies.length > 0, '缺少规则 ' + selector);
    const prop = decl.slice(0, decl.indexOf(':')).trim();
    const value = decl.slice(decl.indexOf(':') + 1).trim();
    const re = new RegExp(prop.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
        + '\\s*:\\s*' + value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&').replace(/\s+/g, '\\s+'));
    assert.ok(bodies.some((b) => re.test(b)), selector + ' 缺少声明 ' + decl);
}

const mq900 = mediaBlocks(css, 'max-width', 900).join('\n');
const mq640 = mediaBlocks(css, 'max-width', 640).join('\n');

test('手机宽度：指挥台单列，480px 详情栏只在桌面基线里', () => {
    has(mq900, '.tasks-layout', 'grid-template-columns: 1fr');
    const base = ruleBodies(css, '.tasks-layout').join('\n');
    assert.match(base, /grid-template-columns:\s*minmax\(0,\s*1fr\)\s*480px/, '桌面双列基线丢了');
    assert.ok(!/\b480px/.test(mq900), '移动端媒体块里不应再出现 480px 双列');
});

test('手机宽度：列表与详情二选一显示，不互相叠成空白', () => {
    has(mq900, '.tasks-layout.show-detail .tasks-main', 'display: none');
    has(mq900, '.tasks-layout:not(.show-detail) .task-detail', 'display: none');
    // 骨架不塌：主列与树/网格子项保住 min-width:0（M2 教训的通用化）
    has(css, '.tasks-main', 'min-width: 0');
});

test('手机宽度：详情是全屏 sheet，给底栏留位', () => {
    has(mq640, '.tasks-layout.show-detail .task-detail', 'position: fixed');
    has(mq640, '.tasks-layout.show-detail .task-detail', 'inset: 0');
    assert.match(mq640, /padding-bottom:\s*calc\(64px \+ env\(safe-area-inset-bottom,\s*0\)\)/);
});

test('Vue 启动兜底在位：mount 抛错摘 v-cloak + 可见报错，不留整页白板', () => {
    assert.match(js, /WPTasksBoot\.run\(boot\)/, 'tasks.js 启动必须走兜底');
    assert.match(boot, /try\s*\{\s*boot\(\);\s*\}\s*catch\s*\(\s*err\s*\)\s*\{\s*fail\(err\);/,
        'boot 必须 try/catch 包住');
    assert.match(boot, /host\.removeAttribute\('v-cloak'\)/, '失败路径必须摘掉 v-cloak');
    assert.match(boot, /指挥台没能启动/, '失败要给人话报错');
    assert.match(boot, /module\.exports = \{ run: run, fail: fail \}/,
        'run/fail 要导出给 tasks_boot 单测');
    // tasks.html 里 tasks-boot.js 必须先于 tasks.js（WPTasksBoot 要先就位）
    const html = read('frontend/tasks.html');
    assert.ok(html.indexOf('tasks-boot.js') < html.indexOf('tasks.js?'),
        'tasks-boot.js 应加载在 tasks.js 之前');
});
