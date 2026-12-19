// 设置页「执行点」卡片：本机 node 只读，远端 node 增删改与连通测试。
// 纯函数经 module.exports 供 Node 单测；页面侧经 mixin 挂进 settings.js。
(function () {
    'use strict';

    function modelsText(models) {
        return Array.isArray(models) ? models.join(', ') : '';
    }

    function parseModels(value) {
        return String(value || '').split(/[,，\s]+/).map(function (s) {
            return s.trim();
        }).filter(function (s, i, all) {
            return s && all.indexOf(s) === i;
        });
    }

    function maxRunningText(value) {
        if (value === null || value === undefined || value === '') { return '继承默认'; }
        if (Number(value) === 0) { return '不限'; }
        return String(value);
    }

    function viaText(node) {
        const n = node || {};
        if (!n.via) { return '直连'; }
        return 'SSH ' + n.via + (n.remote ? ' → ' + n.remote : '');
    }

    function rowView(node) {
        const n = node || {};
        const models = Array.isArray(n.models) ? n.models : [];
        return {
            name: n.name || '', url: n.url || '', via: n.via || '',
            remote: n.remote || '', models: models, model: n.model || '',
            maxRunning: n.maxRunning === undefined ? null : n.maxRunning,
            tokenSet: n.tokenSet === true, modelCount: models.length,
            viaText: viaText(n), maxRunningText: maxRunningText(n.maxRunning),
            tokenText: n.tokenSet === true ? '令牌已配置' : '未配置令牌',
        };
    }

    function view(data) {
        const src = data || {};
        return {
            local: src.local ? rowView(src.local) : null,
            nodes: (Array.isArray(src.nodes) ? src.nodes : []).map(rowView),
            machines: (Array.isArray(src.machines) ? src.machines : []).map(function (h) {
                return {id: h.id || '', name: h.name || h.id || ''};
            }),
        };
    }

    function statusText(state) {
        return {idle: '未测试', loading: '测试中…', ok: '连接成功',
                error: '连接失败'}[state] || state || '未测试';
    }

    function testView(result) {
        const r = result || {};
        return {
            state: r.ok === true ? 'ok' : 'error',
            ok: r.ok === true,
            models: Array.isArray(r.models) ? r.models : [],
            defaultModel: r.defaultModel || '', modelCount: Number(r.modelCount) || 0,
            os: r.os || '', shells: Array.isArray(r.shells) ? r.shells : [],
            defaultCwd: r.defaultCwd || '', error: r.error || '',
        };
    }

    function resultText(result) {
        const r = result || {state: 'idle'};
        if (r.state === 'loading') { return '正在连接执行点…'; }
        if (r.state === 'idle') { return ''; }
        if (r.state === 'error') { return r.error || '连接失败'; }
        const models = r.modelCount || (r.models || []).length;
        return '连接成功 · ' + models + ' 个模型'
            + (r.defaultModel ? ' · 默认 ' + r.defaultModel : '')
            + (r.os ? ' · ' + r.os : '');
    }

    function maxRunningValue(value) {
        if (value === '' || value === null || value === undefined) { return null; }
        const n = Number(value);
        return Number.isInteger(n) && n >= 0 ? n : value;
    }

    function formPayload(form) {
        const f = form || {};
        return {
            name: String(f.name || '').trim(), url: String(f.url || '').trim(),
            token: String(f.token || ''), via: String(f.via || '').trim(),
            remote: String(f.remote || '').trim(), models: parseModels(f.models),
            model: String(f.model || '').trim(), maxRunning: maxRunningValue(f.maxRunning),
        };
    }

    async function request(url, options) {
        const response = await fetch(url, options);
        const data = await response.json().catch(function () { return {}; });
        if (!response.ok) { throw new Error(data.error || ('HTTP ' + response.status)); }
        return data;
    }

    function mixin() {
        return {
            data() {
                return {
                    nodes: [], localNode: null, nodeMachines: [],
                    nodesState: 'loading', nodesError: '', nodesOk: '', nodesBusy: false,
                    editingNodeName: '', nodeTests: {}, nodeFormResult: null,
                    nodeForm: {name: '', url: '', token: '', via: '', remote: '',
                               models: '', model: '', maxRunning: ''},
                };
            },
            mounted() {
                this.loadNodes();
            },
            methods: {
                nodeModelsText: modelsText,
                nodeViaText: viaText,
                nodeMaxRunningText: maxRunningText,
                nodeStatusText: statusText,
                nodeResultText: resultText,
                nodeFormPayload: formPayload,
                async loadNodes() {
                    this.nodesState = 'loading';
                    this.nodesError = '';
                    try {
                        const data = await request('/api/settings/agent-nodes');
                        const rows = view(data);
                        this.nodes = rows.nodes;
                        this.localNode = rows.local;
                        this.nodeMachines = rows.machines;
                        this.nodesState = 'ok';
                    } catch (err) {
                        this.nodesState = 'error';
                        this.nodesError = '加载执行点失败: ' + err.message;
                    }
                },
                resetNodeForm() {
                    this.editingNodeName = '';
                    this.nodeFormResult = null;
                    this.nodeForm = {name: '', url: '', token: '', via: '', remote: '',
                                     models: '', model: '', maxRunning: ''};
                },
                editNode(node) {
                    this.editingNodeName = node.name;
                    this.nodeFormResult = null;
                    this.nodeForm = {
                        name: node.name, url: node.url, token: '', via: node.via,
                        remote: node.remote, models: modelsText(node.models),
                        model: node.model,
                        maxRunning: node.maxRunning === null ? '' : node.maxRunning,
                    };
                    this.$nextTick(function () {
                        const input = document.getElementById('agent-node-name');
                        if (input) { input.focus(); }
                    });
                },
                cancelNodeEdit() {
                    this.resetNodeForm();
                },
                validateNodeForm() {
                    if (!this.nodeForm.name.trim()) { return '请填写执行点名称'; }
                    if (!this.nodeForm.url.trim()) { return '请填写执行点地址'; }
                    return '';
                },
                async saveNode() {
                    if (this.nodesBusy) { return; }
                    const invalid = this.validateNodeForm();
                    if (invalid) { this.nodesError = invalid; this.nodesOk = ''; return; }
                    this.nodesBusy = true;
                    this.nodesError = '';
                    this.nodesOk = '';
                    const editing = !!this.editingNodeName;
                    const url = '/api/settings/agent-nodes'
                        + (editing ? '/' + encodeURIComponent(this.editingNodeName) : '');
                    try {
                        await request(url, {
                            method: editing ? 'PUT' : 'POST',
                            headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify(formPayload(this.nodeForm)),
                        });
                        this.nodesOk = editing ? '执行点已更新' : '执行点已新增';
                        this.resetNodeForm();
                        await this.loadNodes();
                    } catch (err) {
                        this.nodesError = err.message;
                    } finally {
                        this.nodesBusy = false;
                    }
                },
                async removeNode(node) {
                    if (this.nodesBusy) { return; }
                    const ok = await WPCommon.confirm(
                        '删除执行点「' + node.name + '」？已有任务仍保留，但不能再派到该执行点。',
                        {okText: '删除', danger: true});
                    if (!ok) { return; }
                    this.nodesBusy = true;
                    this.nodesError = '';
                    this.nodesOk = '';
                    try {
                        await request('/api/settings/agent-nodes/' + encodeURIComponent(node.name),
                                       {method: 'DELETE'});
                        if (this.editingNodeName === node.name) { this.resetNodeForm(); }
                        this.nodesOk = '已删除「' + node.name + '」';
                        await this.loadNodes();
                    } catch (err) {
                        this.nodesError = err.message;
                    } finally {
                        this.nodesBusy = false;
                    }
                },
                nodeTest(node) {
                    return this.nodeTests[node.name] || {state: 'idle'};
                },
                applyNodeTest(node, result) {
                    const test = testView(result);
                    this.nodeTests = Object.assign({}, this.nodeTests, {[node.name]: test});
                    if (test.ok) {
                        const updated = rowView(Object.assign({}, node, {
                            models: test.models, model: test.defaultModel,
                        }));
                        if (this.localNode && this.localNode.name === node.name) {
                            this.localNode = updated;
                        } else {
                            this.nodes = this.nodes.map(function (n) {
                                return n.name === node.name ? updated : n;
                            });
                        }
                    }
                    return test;
                },
                async testNode(node) {
                    if (this.nodesBusy) { return; }
                    this.nodesBusy = true;
                    this.nodeTests = Object.assign({}, this.nodeTests, {
                        [node.name]: {state: 'loading'},
                    });
                    try {
                        const data = await request('/api/settings/agent-nodes/test', {
                            method: 'POST', headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({name: node.name}),
                        });
                        this.applyNodeTest(node, data);
                    } catch (err) {
                        this.applyNodeTest(node, {ok: false, error: err.message});
                    } finally {
                        this.nodesBusy = false;
                    }
                },
                async testNodeForm() {
                    if (this.nodesBusy) { return; }
                    if (!this.nodeForm.url.trim()) {
                        this.nodeFormResult = {state: 'error', error: '先填写执行点地址'};
                        return;
                    }
                    this.nodesBusy = true;
                    this.nodeFormResult = {state: 'loading'};
                    try {
                        const data = await request('/api/settings/agent-nodes/test', {
                            method: 'POST', headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify(formPayload(this.nodeForm)),
                        });
                        this.nodeFormResult = testView(data);
                    } catch (err) {
                        this.nodeFormResult = {state: 'error', error: err.message};
                    } finally {
                        this.nodesBusy = false;
                    }
                },
            },
        };
    }

    if (typeof window !== 'undefined') {
        window.WPSettingsNodes = {mixin: mixin, view: view, rowView: rowView,
                                  testView: testView, resultText: resultText,
                                  formPayload: formPayload};
    }
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {view: view, rowView: rowView, testView: testView,
                          resultText: resultText, formPayload: formPayload,
                          maxRunningText: maxRunningText, viaText: viaText,
                          statusText: statusText};
    }
})();
