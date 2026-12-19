// 任务创建执行点直接消费 /api/tasks/nodes：复合名可显示、可选、可提交，
// cwd 占位符使用成员内节点自报的 defaultCwd/os。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { makeVm } from './mixin_vm.mjs';

const source = readFileSync(new URL('../../frontend/assets/js/tasks.js', import.meta.url), 'utf8');

function taskOptions(fetchImpl) {
    let options;
    const app = { mixin() { return app; }, mount() { return app; } };
    const empty = { mixin() { return {}; } };
    const sandbox = {
        Vue: { createApp(value) { options = value; return app; } },
        WPTasksBoot: { run(fn) { fn(); } },
        WPTasksOverview: Object.assign({}, empty, { tree: empty, events: empty }),
        WPTasksResult: empty,
        WPWorkItems: empty,
        WPCommon: {
            cwdExample(node) {
                if (node && node.defaultCwd) { return node.defaultCwd; }
                return node && node.os === 'windows' ? 'C:\\work' : '/home/me/project';
            },
            taskCwd(node, value) {
                return String(value || '').trim() || (node && node.defaultCwd) || '';
            },
            taskCwdHint() { return ''; },
        },
        fetch: fetchImpl,
    };
    sandbox.window = sandbox;
    vm.runInContext(source, vm.createContext(sandbox), { filename: 'tasks.js' });
    return options;
}

const nodes = [
    { name: 'local', kind: 'local', os: 'windows' },
    { name: 'XMU', kind: 'federation', os: 'linux' },
    { name: 'XMU/codexmu', kind: 'federation-agent', member: 'XMU',
      os: 'linux', defaultCwd: '/srv/codexmu' },
];

test('复合节点进入远端执行点下拉并使用成员内节点 cwd 占位符', () => {
    const vm = makeVm(taskOptions(), { nodes, runWhere: 'XMU/codexmu' });
    assert.deepEqual(vm.remoteNodes.map((n) => n.name), ['XMU', 'XMU/codexmu']);
    assert.equal(vm.isLocalRun, false);
    assert.equal(vm.remoteCwdPlaceholder, '远端工作目录，如 /srv/codexmu');
});

test('选择复合节点后创建任务原样提交 node 与 cwd', async () => {
    let submitted;
    const options = taskOptions(async (url, init) => {
        submitted = { url, body: JSON.parse(init.body) };
        return { ok: true, json: async () => ({ task: { id: 'task-1' } }) };
    });
    const vm = makeVm(options, {
        nodes, runWhere: 'XMU/codexmu', remoteCwd: '/srv/codexmu/work',
        prompt: '跑成员内节点', mode: 'default',
    });
    vm.select = async () => {};
    vm.loadOverview = async () => {};
    await vm.create();
    assert.equal(submitted.url, '/api/tasks');
    assert.equal(submitted.body.node, 'XMU/codexmu');
    assert.equal(submitted.body.cwd, '/srv/codexmu/work');
});
