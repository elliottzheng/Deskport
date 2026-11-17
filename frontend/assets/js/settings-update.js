// 设置页「联邦更新」卡片 — 本机开关/自拉源、远端构建号看板与「推送本机版本」。
// 单独成文件是因为 settings.js 有 500 行预算；数据与方法经 mixin 挂进同一个
// Vue 应用（mixin 在 settings.js 之前加载，见 settings.html 的 script 顺序）。
// 服务端契约见 docs/federation-update.md。
(function () {
    'use strict';

    function mixin() {
        return {
            data() {
                return {
                    fedHubBuild: '',
                    fedBuilds: {},
                    fedUpdating: {},
                    fedUpdateMsg: {},
                    updEnabled: false,
                    updSource: '',
                    updBusy: false,
                    updMsg: '',
                };
            },
            mounted() {
                this.loadUpdateInfo();
                this.loadUpdateStatus();
            },
            methods: {
            async loadUpdateInfo() {
                try {
                    const r = await fetch('/api/federation/update/info');
                    const d = await r.json().catch(() => ({}));
                    if (!r.ok) { return; }
                    this.fedHubBuild = d.build || '';
                    this.updEnabled = d.enabled === true;
                } catch (err) { /* 看板信息，失败不影响其它设置 */ }
            },
            async loadUpdateStatus() {
                try {
                    const r = await fetch('/api/settings/federation/update-status');
                    const d = await r.json().catch(() => ({}));
                    if (!r.ok) { return; }
                    this.fedHubBuild = d.hubBuild || this.fedHubBuild;
                    const map = {};
                    (d.members || []).forEach(m => { map[m.id] = m; });
                    this.fedBuilds = map;
                } catch (err) { /* 同上 */ }
            },
            async saveUpdateConfig() {
                this.updBusy = true;
                this.updMsg = '';
                try {
                    const r = await fetch('/api/settings/federation/update-config', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ enabled: this.updEnabled, source: this.updSource }),
                    });
                    const d = await r.json().catch(() => ({}));
                    if (!r.ok) { throw new Error(d.error || ('HTTP ' + r.status)); }
                    this.updMsg = '已保存';
                    setTimeout(() => { this.updMsg = ''; }, 2500);
                } catch (err) {
                    this.updMsg = '保存失败: ' + err.message;
                } finally {
                    this.updBusy = false;
                }
            },
            remoteBuild(r) {
                const m = this.fedBuilds[r.id];
                return m && m.build ? m.build : '';
            },
            remoteUpdateHint(r) {
                const m = this.fedBuilds[r.id];
                if (!m) { return ''; }
                if (m.error) { return m.error; }
                if (m.enabled === false) { return '对方没开联邦更新（那台机器的设置页里打开）'; }
                if (m.build && this.fedHubBuild && m.build === this.fedHubBuild) { return '与本机一致'; }
                return m.build ? '落后本机' : '';
            },
            async pushUpdate(r) {
                if (!r.id || this.fedUpdating[r.id]) { return; }
                const name = r.name || r.id;
                if (!confirm('把本机当前版本推给「' + name + '」并让它重启？\n更新期间那台机器网页会短暂中断，失败会自动回滚。')) { return; }
                this.fedUpdating = Object.assign({}, this.fedUpdating, { [r.id]: true });
                this.fedUpdateMsg = Object.assign({}, this.fedUpdateMsg, { [r.id]: '推送中…' });
                try {
                    const resp = await fetch('/api/settings/federation/update-remote', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ id: r.id }),
                    });
                    const d = await resp.json().catch(() => ({}));
                    if (!resp.ok) {
                        const why = d.error || (d.member && d.member.error) || ('HTTP ' + resp.status);
                        throw new Error(why);
                    }
                    this.fedUpdateMsg = Object.assign({}, this.fedUpdateMsg, { [r.id]: '已受理，等它重启…' });
                    this.pollUpdate(r.id);
                } catch (err) {
                    this.fedUpdateMsg = Object.assign({}, this.fedUpdateMsg, { [r.id]: '失败: ' + err.message });
                } finally {
                    this.fedUpdating = Object.assign({}, this.fedUpdating, { [r.id]: false });
                }
            },
            async pollUpdate(id) {
                const labels = { done: '完成', applied: '已落盘（待重启）', 'rolled-back': '失败已回滚',
                                 failed: '失败', 'dry-run': '预演' };
                for (let i = 0; i < 40; i++) {
                    await new Promise(res => setTimeout(res, 3000));
                    try {
                        const r = await fetch('/api/settings/federation/update-status?id=' + encodeURIComponent(id));
                        const d = await r.json().catch(() => ({}));
                        const m = (d.members || [])[0];
                        if (!m) { continue; }
                        this.fedBuilds = Object.assign({}, this.fedBuilds, { [id]: m });
                        const st = m.status || {};
                        const text = st.state && st.state !== 'running'
                            ? (labels[st.state] || st.state) + (st.message ? '：' + st.message : '')
                            : '更新中…' + (st.step ? ' ' + st.step : '');
                        this.fedUpdateMsg = Object.assign({}, this.fedUpdateMsg, { [id]: text });
                        if (st.state && st.state !== 'running') { return; }
                    } catch (err) { /* 重启期间连不上属正常 */ }
                }
                this.fedUpdateMsg = Object.assign({}, this.fedUpdateMsg, { [id]: '轮询超时，刷新页面看结果' });
            }
            },
        };
    }

    window.WPSettingsUpdate = { mixin: mixin };
})();
