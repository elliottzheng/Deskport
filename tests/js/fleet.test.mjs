// 机群页纯函数原生单测（check_frontend 门禁包含 node --test）。
// 取代此前 Python 里 node -e 片段抽测 scopeText/canBrowseFiles 的做法
// （Gemini 四次复审第二项）；那两处 Python 用例仍保留作兼容回归。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fleet from '../../frontend/assets/js/fleet.js';

const { fmtPollTime, ageText, transportText, transportTitle, scopeText,
        canBrowseFiles, freeText, buildView, diskView, legacyText } = fleet;

// 与 common.js WPCommon.fmtSize 同口径的注入桩（freeText/diskView 可注入）
const fmtSize = n => n + ' B';

test('导出面齐全，Node 下无 Vue/window 也能加载', () => {
    for (const fn of [fmtPollTime, ageText, transportText, transportTitle,
                      scopeText, canBrowseFiles, freeText, buildView,
                      diskView, legacyText]) {
        assert.equal(typeof fn, 'function');
    }
});

test('scopeText 解析嵌套 capabilities，不渲染 nodes/actors 对象', () => {
    const m = { scope: { nodes: ['local'], actors: { 'hub-owner': 'full-scope' },
        capabilities: { tasks: 'write', exec: 'read', files: 'none',
                        terminal: true, update: false, apps: ['a', 'b'] } } };
    assert.equal(scopeText(m), '共享 tasks=write exec=read terminal apps=a,b');
    assert.doesNotMatch(scopeText(m), /object/);
});

test('scopeText 兼容旧扁平 scope，只展示开着的能力', () => {
    assert.equal(scopeText({ scope: { exec: 'write', tasks: 'write' } }),
                 '共享 tasks=write exec=write');
    assert.equal(scopeText({ scope: { files: 'read', update: true } }),
                 '共享 files=read update');
    // terminal/update 只认严格 true，truthy 字符串不算开
    assert.equal(scopeText({ scope: { terminal: 'yes', update: 1 } }), '');
});

test('scopeText 全关/空值返回空串（模板据此不渲染分隔符）', () => {
    assert.equal(scopeText({ scope: { capabilities: {
        tasks: 'none', exec: 'none', files: 'off',
        terminal: false, update: false, apps: [] } } }), '');
    assert.equal(scopeText({ scope: {} }), '');
    assert.equal(scopeText({}), '');
    assert.equal(scopeText(null), '');
    assert.equal(scopeText(undefined), '');
    // capabilities 非对象时回退到 scope 本身，不崩
    assert.equal(scopeText({ scope: { capabilities: 'x', exec: 'write' } }),
                 '共享 exec=write');
});

test('canBrowseFiles: files=false 不浏览，WS 即使 files=true 也不浏览', () => {
    assert.equal(canBrowseFiles({ transport: 'ws', files: true }), false);
    assert.equal(canBrowseFiles({ transport: 'ws', files: false }), false);
    assert.equal(canBrowseFiles({ transport: 'pull', files: false }), false);
    assert.equal(canBrowseFiles({ transport: 'pull', files: true }), true);
    assert.equal(canBrowseFiles({ transport: 'local', files: true }), true);
    assert.equal(canBrowseFiles({ transport: 'local', files: false }), false);
    assert.equal(canBrowseFiles({}), false);
    assert.equal(canBrowseFiles(null), false);
});

test('freeText 磁盘展示：有数格式化，缺数/空值未知', () => {
    const m = { summary: { disk: { freeBytes: 30, totalBytes: 100 } } };
    assert.equal(freeText(m, fmtSize), '30 B 可用 / 100 B');
    // freeBytes 缺失按 0
    assert.equal(freeText({ summary: { disk: { totalBytes: 100 } } }, fmtSize),
                 '0 B 可用 / 100 B');
    assert.equal(freeText({ summary: { disk: { freeBytes: 30 } } }, fmtSize), '未知');
    assert.equal(freeText({ summary: {} }, fmtSize), '未知');
    assert.equal(freeText({}, fmtSize), '未知');
    assert.equal(freeText(null, fmtSize), '未知');
    // 未注入且无 WPCommon 全局时降级未知，不抛 ReferenceError
    assert.equal(freeText(m), '未知');
});

test('diskView 行显隐：WS 没报 disk 整行藏，pull 没报显示未知', () => {
    const wsDisk = { ok: true, transport: 'ws',
                     summary: { disk: { freeBytes: 1, totalBytes: 2 }, runningTasks: 3 } };
    assert.deepEqual(diskView(wsDisk, fmtSize),
                     { show: true, text: '1 B 可用 / 2 B', runningTasks: 3 });
    assert.equal(diskView({ ok: true, transport: 'ws', summary: {} }, fmtSize).show, false);
    assert.deepEqual(diskView({ ok: true, transport: 'pull', summary: {} }, fmtSize),
                     { show: true, text: '未知', runningTasks: 0 });
    assert.equal(diskView({ ok: false, transport: 'pull',
                            summary: { disk: { totalBytes: 2 } } }, fmtSize).show, false);
    assert.deepEqual(diskView(null, fmtSize),
                     { show: false, text: '未知', runningTasks: 0 });
});

test('buildView 构建展示：一致/不一致/未知与 WS 无 build 藏行', () => {
    assert.deepEqual(buildView({ ok: true, transport: 'ws', summary: { build: 'b2' } }, 'b2'),
                     { show: true, text: 'b2', stale: false, verdict: '与本机一致' });
    assert.deepEqual(buildView({ ok: true, transport: 'ws', summary: { build: 'b1' } }, 'b2'),
                     { show: true, text: 'b1', stale: true, verdict: '与本机不一致' });
    // WS 没报 build：整行不显示，不拿未知占位
    assert.equal(buildView({ ok: true, transport: 'ws', summary: {} }, 'b2').show, false);
    // pull 没报 build：显示未知且无判定
    assert.deepEqual(buildView({ ok: true, transport: 'pull', summary: {} }, 'b2'),
                     { show: true, text: '未知', stale: false, verdict: '' });
    // 离线不显示构建行，哪怕有旧 build
    assert.equal(buildView({ ok: false, transport: 'pull', summary: { build: 'b1' } }, 'b2').show,
                 false);
    // 空值不崩
    assert.deepEqual(buildView(null, ''),
                     { show: false, text: '未知', stale: false, verdict: '' });
    assert.deepEqual(buildView({}, 'b2'),
                     { show: false, text: '未知', stale: false, verdict: '' });
});

test('legacyText 只标注被合并的旧 pull 条目', () => {
    assert.equal(legacyText({ legacy: [{ id: 'xmu-old' }, { id: 'xmu-2' }] }),
                 '旧 pull 条目 xmu-old, xmu-2 已合并');
    assert.equal(legacyText({ legacy: [] }), '');
    assert.equal(legacyText({}), '');
    assert.equal(legacyText(null), '');
});

test('同名 WS 成员各占一行，展示判定互不串行', () => {
    // 服务端不按 name 合并 WS 成员（key=m.id）；前端逐行判定，
    // 同名两行 scope/build/legacy 各算各的，浏览入口都不给。
    const rows = [
        { id: 'ws-a', name: 'XMU', ok: true, transport: 'ws', files: true,
          scope: { capabilities: { tasks: 'write' } },
          summary: { build: 'b2' }, legacy: [{ id: 'xmu-pull' }] },
        { id: 'ws-b', name: 'XMU', ok: true, transport: 'ws', files: true,
          scope: { capabilities: { exec: 'read' } },
          summary: { build: 'b1' }, legacy: [] },
        { id: 'pull-1', name: 'XMU', ok: true, transport: 'pull', files: true,
          summary: { build: 'b2' } },
    ];
    assert.equal(new Set(rows.map(m => m.id)).size, 3);
    assert.deepEqual(rows.map(m => scopeText(m)),
                     ['共享 tasks=write', '共享 exec=read', '']);
    assert.deepEqual(rows.map(m => buildView(m, 'b2').verdict),
                     ['与本机一致', '与本机不一致', '与本机一致']);
    assert.deepEqual(rows.map(m => legacyText(m)),
                     ['旧 pull 条目 xmu-pull 已合并', '', '']);
    assert.deepEqual(rows.map(m => canBrowseFiles(m)), [false, false, true]);
});

test('transportText/Title 覆盖 ws/local/pull 与空值回退', () => {
    assert.equal(transportText({ transport: 'ws' }), 'WS');
    assert.equal(transportText({ transport: 'local' }), '本机');
    assert.equal(transportText({ transport: 'pull' }), 'pull');
    assert.equal(transportText({}), 'pull');
    assert.equal(transportText(null), 'pull');
    assert.match(transportTitle({ transport: 'ws' }), /WebSocket/);
    assert.equal(transportTitle({ transport: 'local' }), 'hub 本机');
    assert.match(transportTitle(null), /旧通道/);
});

test('ageText/fmtPollTime 边界与空值', () => {
    assert.equal(ageText(null), '');
    assert.equal(ageText(undefined), '');
    assert.equal(ageText(0), '0 秒');
    assert.equal(ageText(59), '59 秒');
    assert.equal(ageText(60), '1 分钟');
    assert.equal(ageText(3599), '59 分钟');
    assert.equal(ageText(3600), '1 小时');
    assert.equal(ageText(86399), '23 小时');
    assert.equal(ageText(86400), '1 天');
    assert.equal(fmtPollTime(0), '');
    assert.equal(fmtPollTime(null), '');
    // 用本地时间构造，避免时区影响期望值
    const ts = new Date(2026, 0, 5, 9, 7).getTime() / 1000;
    assert.equal(fmtPollTime(ts), '01-05 09:07');
});
