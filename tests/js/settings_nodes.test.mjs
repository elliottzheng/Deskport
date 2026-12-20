import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import nodes from '../../frontend/assets/js/settings-nodes.js';

const {view, rowView, statusText, testView, applyNodeTest, resultText, formPayload,
       deployPayload, deployStatusView, deployResultText, maxRunningText, viaText} = nodes;

test('view: 本机只读 + 远端列表 + SSH 主机选项，缺字段不白屏', () => {
    const v = view({
        local: {name: 'local', url: 'http://127.0.0.1:8622', tokenSet: true,
                models: ['m1'], model: 'm1', maxRunning: 0},
        nodes: [{name: '远端', url: 'http://10.0.0.2:8622', via: 'h1',
                 remote: '127.0.0.1:8622', tokenSet: false, models: ['a', 'b']}],
        machines: [{id: 'h1', name: '跳板机'}],
    });
    assert.equal(v.local.name, 'local');
    assert.equal(v.local.tokenText, '令牌已配置');
    assert.equal(v.local.maxRunningText, '不限');
    assert.equal(v.nodes[0].modelCount, 2);
    assert.equal(v.nodes[0].viaText, 'SSH h1 → 127.0.0.1:8622');
    assert.deepEqual(v.machines, [{id: 'h1', name: '跳板机'}]);
    assert.deepEqual(view(null), {local: null, nodes: [], machines: []});
});

test('rowView: 不读取或回显 token 明文', () => {
    const row = rowView({name: 'n', token: 'secret-token-value', tokenSet: true});
    assert.equal(row.tokenSet, true);
    assert.equal('token' in row, false);
    assert.equal(JSON.stringify(row).includes('secret-token-value'), false);
});

test('连接状态与测试结果文案覆盖成功、失败、空态', () => {
    assert.equal(statusText('idle'), '未测试');
    assert.equal(statusText('loading'), '测试中…');
    assert.equal(statusText('ok'), '连接成功');
    assert.equal(statusText('error'), '连接失败');
    const ok = testView({ok: true, models: ['a', 'b'], defaultModel: 'b', os: 'linux'});
    assert.equal(ok.state, 'ok');
    assert.equal(resultText(ok), '连接成功 · 2 个模型 · 默认 b · linux');
    assert.equal(resultText({state: 'error', error: '超时'}), '超时');
    assert.equal(resultText({state: 'idle'}), '');
});

test('applyNodeTest: 只更新测试结果，不污染节点的配置字段', () => {
    const configured = {name: 'n', models: ['configured'], model: 'configured-default'};
    const before = JSON.stringify(configured);
    const tests = applyNodeTest({}, configured, {
        ok: true, models: ['reported-a', 'reported-b'], defaultModel: 'reported-b',
    });
    assert.equal(JSON.stringify(configured), before);
    assert.deepEqual(tests.n.models, ['reported-a', 'reported-b']);
    assert.equal(tests.n.defaultModel, 'reported-b');
    assert.deepEqual(configured.models, ['configured']);
    assert.equal(configured.model, 'configured-default');
});

test('settings.html: 执行点脚本只引入一次', () => {
    const html = readFileSync(new URL('../../frontend/settings.html', import.meta.url), 'utf8');
    const matches = html.match(/<script src="\/assets\/js\/settings-nodes\.js\?v=__BUILD__"><\/script>/g) || [];
    assert.equal(matches.length, 1);
});

test('formPayload: 模型去重、maxRunning 空值归一，token 原样交给服务端', () => {
    const body = formPayload({name: ' n ', url: ' http://n ', token: '',
                              via: '', remote: '', models: 'a, b，a',
                              model: ' b ', maxRunning: ''});
    assert.deepEqual(body, {name: 'n', url: 'http://n', token: '', via: '', remote: '',
                            models: ['a', 'b'], model: 'b', maxRunning: null});
    assert.equal(formPayload({maxRunning: 0}).maxRunning, 0);
    assert.equal(formPayload({maxRunning: 3}).maxRunning, 3);
});

test('via 与并发上限显示：直连、隧道、继承、不限', () => {
    assert.equal(viaText({}), '直连');
    assert.equal(viaText({via: 'h1'}), 'SSH h1');
    assert.equal(viaText({via: 'h1', remote: '127.0.0.1:9'}), 'SSH h1 → 127.0.0.1:9');
    assert.equal(maxRunningText(null), '继承默认');
    assert.equal(maxRunningText(0), '不限');
    assert.equal(maxRunningText(4), '4');
});

test('deployPayload: 默认端口与两个开关，名称和主机去空白', () => {
    assert.deepEqual(deployPayload({hostId: ' h1 ', name: ' n ', port: ''}), {
        hostId: 'h1', name: 'n', port: 8622, syncKimiConfig: true, installKimi: true,
    });
    assert.deepEqual(deployPayload({hostId: 'h1', port: 9000,
                                    syncKimiConfig: false, installKimi: false}), {
        hostId: 'h1', name: '', port: 9000, syncKimiConfig: false, installKimi: false,
    });
});

test('deployStatusView/deployResultText: 进度、成功与失败步骤可读', () => {
    const running = deployStatusView({state: 'running', steps: [
        {name: '预检', state: 'ok', message: 'Linux'},
        {name: '启动服务', state: 'running', message: ''},
    ]});
    assert.equal(running.steps.length, 2);
    assert.equal(deployResultText(running), '部署中… 启动服务');
    assert.equal(deployResultText({state: 'ok', nodeName: 'n'}), '部署完成 · n');
    assert.equal(deployResultText({state: 'failed', error: '权限不足', steps: [
        {name: '启动服务', state: 'failed', message: '权限不足'},
    ]}), '部署失败（启动服务）：权限不足');
});
