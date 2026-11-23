// 文件页「打包下载」走隐藏表单 POST（批次 G4）——mixi n 级 DOM 桩测试。
// 背景：旧实现 fetch 后 r.blob() 整包缓冲，1.3GB 文件夹在手机上先把内存
// 撑爆才弹下载（11-17 主人报「下载文件夹 zip 不起作用」，服务端同时刻
// 200，是客户端缓冲败）。改表单提交：浏览器原生流式落盘，不占内存，
// Content-Disposition 的文件名自动生效。
// 跑法：node --test tests/js/（tools/check_frontend.py 门禁含这一步）
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

// 模块挂 window.FilesMethodsOps：加载前造一个 window 壳
globalThis.window = {};
await import(pathToFileURL(path.join(
    root, 'frontend/assets/js/files-methods-ops.js')).href);
const ops = globalThis.window.FilesMethodsOps;

function fakeDom() {
    const byId = {};
    const created = [];
    const realDoc = globalThis.document;
    globalThis.document = {
        getElementById: id => byId[id] || null,
        createElement: tag => {
            const el = {
                tagName: tag.toUpperCase(), id: '', name: '', hidden: false,
                type: '', value: '', method: '', action: '', target: '',
                style: {}, children: [], innerHTML: '', onload: null,
                appendChild(c) { this.children.push(c); },
                submit() { this.submitted = true; },
            };
            created.push(el);
            return el;
        },
        body: {
            appendChild(el) { if (el.id) { byId[el.id] = el; } },
        },
    };
    return {
        byId, created,
        restore: () => { globalThis.document = realDoc; },
    };
}

function vm(extra) {
    return Object.assign({
        machine: '', entries: [], busyZip: false,
        toastMsg(text) { this.toast = text; },
    }, extra || {});
}

test('downloadPaths: 文件夹走隐藏表单 POST，paths 进隐藏域', () => {
    const dom = fakeDom();
    try {
        const v = vm();
        ops.downloadPaths.call(v, ['E:/事项/默认工作空间', 'E:/事项/远程']);
        const form = dom.byId['zip-download-form'];
        const frame = dom.byId['zip-download-frame'];
        assert.ok(form && frame, 'form/iframe 应已创建并挂上 body');
        assert.equal(form.method, 'POST');
        assert.equal(form.action, '/api/files/zip');
        assert.equal(form.target, 'zip-download-frame');
        assert.equal(frame.hidden, true);
        assert.deepEqual(form.children.map(i => i.value),
                         ['E:/事项/默认工作空间', 'E:/事项/远程']);
        assert.equal(form.submitted, true);
        assert.equal(v.busyZip, true);            // 打包中状态置位
        assert.match(v.toast, /打包中/);           // 告知可能要几分钟
    } finally {
        dom.restore();
    }
});

test('downloadPaths: 单文件仍走 <a download>（不绕表单）', () => {
    const dom = fakeDom();
    try {
        const downloaded = [];
        const v = vm({
            entries: [{ path: 'E:/a/b.txt', type: 'file' }],
            doDownloadOne(p) { downloaded.push(p); },
        });
        ops.downloadPaths.call(v, ['E:/a/b.txt']);
        assert.deepEqual(downloaded, ['E:/a/b.txt']);
        assert.ok(!dom.byId['zip-download-form'], '单文件不该建表单');
        assert.equal(v.busyZip, false);
    } finally {
        dom.restore();
    }
});

test('downloadPaths: 成员机多选/文件夹走打包（machine 表单域，中枢联邦流式）', () => {
    const dom = fakeDom();
    try {
        const v = vm({ machine: 'ai-xmyz' });
        ops.downloadPaths.call(v, ['E:/a', 'E:/b']);
        assert.match(v.toast, /成员打包中/);
        const form = dom.byId['zip-download-form'];
        assert.ok(form, '成员打包也要建表单');
        const values = form.children.map(i => i.value);
        assert.ok(values.includes('ai-xmyz'), 'machine 必须以表单域携带（JSON body 会被联邦守卫剥）');
        assert.deepEqual(values.slice(1), ['E:/a', 'E:/b'], 'machine 在前，paths 随后');
        assert.equal(v.busyZip, true);
    } finally {
        dom.restore();
    }
});

test('downloadPaths: 成员机单文件仍走 <a download>（不绕表单）', () => {
    const dom = fakeDom();
    try {
        const downloaded = [];
        const v = vm({
            machine: 'ai-xmyz',
            entries: [{ path: 'E:/a/b.txt', type: 'file' }],
            doDownloadOne(p) { downloaded.push(p); },
        });
        ops.downloadPaths.call(v, ['E:/a/b.txt']);
        assert.deepEqual(downloaded, ['E:/a/b.txt']);
        assert.ok(!dom.byId['zip-download-form'], '单文件不该建表单');
    } finally {
        dom.restore();
    }
});

test('源码纪律：downloadPaths 不再 fetch+blob 整包缓冲', () => {
    const src = readFileSync(path.join(
        root, 'frontend/assets/js/files-methods-ops.js'), 'utf8')
        .replace(/\r\n/g, '\n');
    const body = src.slice(src.indexOf('downloadPaths(paths)'));
    const fn = body.slice(0, body.indexOf('\n        },'));
    const code = fn.replace(/^\s*\/\/.*$/gm, '');   // 剥注释：说明里会提到旧形态
    assert.ok(!/r\.blob\(\)/.test(code), '不许回退到整包 blob 缓冲');
    assert.ok(!/await fetch/.test(code), '打包不走 fetch');
    assert.ok(/zip-download-form/.test(fn), '必须走隐藏表单 POST');
    assert.ok(!/createObjectURL/.test(code), '表单下载不需要 objectURL');
});
