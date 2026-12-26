// 设置页「联邦」相关的可写目录 / 完全文件访问 / 联邦更新 — 卡片的数据与方法。
// 单独成文件是因为 settings.js 有 500 行预算；经 mixin 挂进同一个 Vue 应用
// （mixin 在 settings.js 之前加载，见 settings.html 的 script 顺序）。
// 服务端契约见 docs/federation-files.md 与 docs/federation-update.md。
(function () {
    'use strict';

    function summaryWarning(stale, reason) {
        return stale ? (reason || '更新摘要未绑定当前 build，可能属于旧构建') : '';
    }
    function nodeHealthText(node) {
        return node && node.health ? node.health : '健康未知';
    }
    function deltaText(delta) {
        if (!delta) { return '版本未知'; }
        const byCode = delta.compareBy === 'codeRev'
            || (delta.compareBy !== 'build' && delta.hubCodeRev && delta.memberCodeRev);
        if (byCode) {
            const codeMatch = delta.codeRevMatch === true
                || (delta.codeRevMatch == null && delta.hubCodeRev === delta.memberCodeRev);
            if (!codeMatch) { return '代码版本不同，需更新'; }
            if (!delta.summaryMatch) { return '同代码（摘要不同）'; }
            return delta.buildMatch ? '同代码' : '同代码（构建戳不同）';
        }
        if (!delta.memberBuild || !delta.hubBuild) { return '构建未知'; }
        if (!delta.buildMatch) { return '需更新：' + delta.memberBuild + ' → ' + delta.hubBuild; }
        if (!delta.summaryMatch) { return '构建一致，摘要不同'; }
        return '构建与摘要一致';
    }
    function pushResultText(row) {
        if (!row) { return ''; }
        if (row.ok) {
            return row.member && row.member.deferred ? '已收下，等空闲后应用' : '已受理，等它重启…';
        }
        return '失败: ' + (row.error || '未知原因');
    }

    // 轮询判定 (Gemini 二次复审#2): 与服务端 pushState/目标 build
    // 对齐——failed/offline 立即终局; done/applied 只认成员 build 已
    // 到目标, 旧 done (build 未到目标) 继续等, 不提前报完成
    function pollVerdict(m, hubBuild) {
        const labels = { done: '完成', applied: '已落盘（待重启）',
                         'rolled-back': '失败已回滚', failed: '失败',
                         offline: '离线（上线自动补推）', 'dry-run': '预演' };
        const st = (m && m.status) || {};
        const push = (m && m.pushState) || '';
        const target = (m && m.targetBuild) || hubBuild || '';
        const atTarget = !target || (m && m.build === target);
        let state = st.state || '';
        if (push === 'failed' || push === 'offline') { state = push; }
        else if ((state === 'done' || state === 'applied') && !atTarget) {
            state = 'running';
        }
        const terminal = !!state && state !== 'running' && state !== 'pending';
        const text = terminal
            ? (labels[state] || state) + (st.message ? '：' + st.message : '')
            : '更新中…' + ((st.step || push) ? ' ' + (st.step || push) : '');
        return { state: state, terminal: terminal, text: text };
    }
    function mixin() {
        return {
            data() {
                return {
                    fedRoots: [],
                    fedRootsState: 'loading',   // 空列表只有 ok 时才等于"确实为空"
                    newFedRoot: '',
                    rootsError: '',
                    rootsOk: '',
                    rootsBusy: false,
                    fedAllowAll: false,
                    allowAllBusy: false,
                    fedHubBuild: '',
                    fedHubCommit: '',
                    fedHubCodeRev: '',
                    fedHubDirty: false,
                    fedBuilds: {},
                    fedUpdating: {},
                    fedUpdateMsg: {},
                    fedUpdateInfo: null,   // 本机当前版本的更新摘要（缺什么/多急/断什么）
                    fedUpdateStale: false,
                    fedUpdateReason: '',
                    fedUpdateAllBusy: false,
                    fedUpdateAllMsg: '',
                    fedUpdateResults: [],
                    fedUpdateSkipped: [],
                    updEnabled: false,
                    updSource: '',
                    updBusy: false,
                    updMsg: '',
                    // 邀请接入（批次 JOIN）：hub 面生成/吊销邀请码；成员面敲门加入
                    joinInvite: null,
                    joinBusy: false,
                    joinHub: '',
                    joinCode: '',
                    joinId: '',
                    joinName: '',
                    joinMsg: '',
                    joinError: '',
                };
            },
            computed: {
                joinFedTokenOk() { return !!String(this.fedToken || '').trim(); },
                inviteMinutes() {
                    return this.joinInvite ? Math.ceil(this.joinInvite.expiresInSec / 60) : 0;
                },
            },
            mounted() {
                this.loadUpdateInfo();
                this.loadUpdateStatus();
                this.loadJoinInvite();
                this.loadHostHint();
            },
            methods: {
        addFedRoot() {
            const path = this.newFedRoot.trim();
            if (!path) { return; }
            if (!this.fedRoots.includes(path)) { this.fedRoots.push(path); }
            this.newFedRoot = '';
        },
        removeFedRoot(index) {
            this.fedRoots.splice(index, 1);
        },
        async saveAllowAll() {
            if (this.allowAllBusy) { return; }
            this.allowAllBusy = true;
            this.rootsError = '';
            this.rootsOk = '';
            try {
                const r = await fetch('/api/settings/federation/roots', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ allowAll: this.fedAllowAll }),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                this.fedAllowAll = data.allowAllWrite === true;
                this.rootsOk = this.fedAllowAll
                    ? '已开启完全文件访问（立即生效）'
                    : '已关闭完全文件访问，写请求回到目录白名单';
                setTimeout(() => { this.rootsOk = ''; }, 3000);
            } catch (err) {
                this.rootsError = '保存失败: ' + err.message;
                this.fedAllowAll = !this.fedAllowAll;   // 回滚勾选状态
            } finally {
                this.allowAllBusy = false;
            }
        },
        toggleFullAccess(r, on) {
            r.files = !!on;
            r.filesWrite = !!on;
        },
        async saveRoots() {
            if (this.rootsBusy) { return; }
            this.rootsError = '';
            this.rootsOk = '';
            this.rootsBusy = true;
            try {
                const r = await fetch('/api/settings/federation/roots', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ roots: this.fedRoots, allowAll: this.fedAllowAll }),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                this.fedRoots = data.roots || [];
                this.fedAllowAll = data.allowAllWrite === true;
                this.fedRootsState = 'ok';
                this.rootsOk = this.fedRoots.length
                    ? ('已保存 ' + this.fedRoots.length + ' 个可写目录，立即生效（无需重启）')
                    : '已清空：带 X-Deskport-From 的联邦转发写现在一律 403（本机自己的文件操作不受影响）';
                setTimeout(() => { this.rootsOk = ''; }, 3000);
            } catch (err) {
                this.rootsError = err.message;
            } finally {
                this.rootsBusy = false;
            }
        },
            async loadHostHint() {
                try {
                    const r = await fetch('/api/settings/federation');
                    const d = await r.json().catch(() => ({}));
                    const hint = d.hostHint || '';
                    if (hint && !this.joinId) { this.joinId = hint; }
                    if (hint && !this.joinName) { this.joinName = hint; }
                } catch (err) { /* 预填失败不碍事 */ }
            },
            async loadJoinInvite() {
                try {
                    const r = await fetch('/api/settings/federation/invite');
                    const d = await r.json().catch(() => ({}));
                    this.joinInvite = d.invite || null;
                } catch (err) { /* 看板信息，失败不打扰 */ }
            },
            async genInvite() {
                this.joinBusy = true;
                this.joinMsg = '';
                this.joinError = '';
                try {
                    const r = await fetch('/api/settings/federation/invite', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({}),
                    });
                    const d = await r.json().catch(() => ({}));
                    if (!r.ok) { throw new Error(d.error || ('HTTP ' + r.status)); }
                    this.joinInvite = d.invite || null;
                } catch (err) {
                    this.joinError = '生成失败: ' + err.message;
                } finally {
                    this.joinBusy = false;
                }
            },
            async revokeInvite() {
                this.joinBusy = true;
                this.joinMsg = '';
                this.joinError = '';
                try {
                    const r = await fetch('/api/settings/federation/invite', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ revoke: true }),
                    });
                    const d = await r.json().catch(() => ({}));
                    if (!r.ok) { throw new Error(d.error || ('HTTP ' + r.status)); }
                    this.joinInvite = null;
                    this.joinMsg = '已作废旧邀请码';
                    setTimeout(() => { this.joinMsg = ''; }, 2500);
                } catch (err) {
                    this.joinError = '作废失败: ' + err.message;
                } finally {
                    this.joinBusy = false;
                }
            },
            inviteText() {
                const inv = this.joinInvite;
                if (!inv) { return ''; }
                return 'hub 地址：' + (inv.hint || location.origin)
                    + '\n邀请码：' + inv.code
                    + '\n（约 ' + Math.ceil(inv.expiresInSec / 60) + ' 分钟内有效，仅可用一次；'
                    + '在本机设置页「加入联邦」里填入）';
            },
            async copyInvite() {
                this.joinMsg = '';
                this.joinError = '';
                try {
                    await navigator.clipboard.writeText(this.inviteText());
                    this.joinMsg = '已复制邀请文本';
                    setTimeout(() => { this.joinMsg = ''; }, 2500);
                } catch (err) {
                    this.joinError = '复制失败（浏览器没给剪贴板权限）: ' + err.message;
                }
            },
            async joinFederation() {
                if (this.joinBusy) { return; }
                this.joinBusy = true;
                this.joinMsg = '';
                this.joinError = '';
                try {
                    const r = await fetch('/api/settings/federation/join', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ hub: this.joinHub, code: this.joinCode,
                                               id: this.joinId, name: this.joinName }),
                    });
                    const d = await r.json().catch(() => ({}));
                    if (!r.ok || !d.ok) { throw new Error(d.error || ('HTTP ' + r.status)); }
                    this.joinMsg = d.note || '已加入对方联邦';
                    this.joinCode = '';
                } catch (err) {
                    this.joinError = '加入失败: ' + err.message;
                } finally {
                    this.joinBusy = false;
                }
            },
            async loadUpdateInfo() {
                try {
                    const r = await fetch('/api/federation/update/info');
                    const d = await r.json().catch(() => ({}));
                    if (!r.ok) { return; }
                    this.fedHubBuild = d.build || '';
                    this.fedHubCommit = d.commit || '';
                    this.fedHubCodeRev = d.codeRev || '';
                    this.fedHubDirty = d.dirty === true;
                    this.updEnabled = d.enabled === true;
                } catch (err) { /* 看板信息，失败不影响其它设置 */ }
            },
            async loadUpdateStatus() {
                try {
                    const r = await fetch('/api/settings/federation/update-status');
                    const d = await r.json().catch(() => ({}));
                    if (!r.ok) { return; }
                    this.fedHubBuild = d.hubBuild || this.fedHubBuild;
                    this.fedHubCommit = d.hubCommit || this.fedHubCommit;
                    this.fedHubCodeRev = d.hubCodeRev || this.fedHubCodeRev;
                    this.fedHubDirty = d.hubDirty === true;
                    this.fedUpdateStale = d.hubUpdateStale === true;
                    this.fedUpdateReason = d.hubUpdateReason || '';
                    this.fedUpdateInfo = d.hubUpdate && d.hubUpdate.title ? d.hubUpdate : null;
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
            remoteCodeRev(r) {
                const m = this.fedBuilds[r.id];
                if (!m) { return ''; }
                if (m.codeRev) { return m.codeRev; }
                const commit = m.commit || '';
                return commit ? commit + (m.dirty === true ? '-dirty' : '') : '';
            },
            shortCodeRev(rev) {
                const text = String(rev || '');
                return text.length > 16 ? text.slice(0, 12) + '…' : text;
            },
            remoteNodes(r) {
                const m = this.fedBuilds[r.id];
                return m && Array.isArray(m.nodes) ? m.nodes : [];
            },
            remoteNodesError(r) {
                const m = this.fedBuilds[r.id];
                return m && m.nodesError ? m.nodesError : '';
            },
            nodeText(node) {
                return nodeHealthText(node);
            },
            remoteDeltaText(r) {
                const m = this.fedBuilds[r.id];
                return deltaText(m && m.delta);
            },
            remoteUpdateHint(r) {
                const m = this.fedBuilds[r.id];
                if (!m) { return ''; }
                if (m.error) { return m.error; }
                if (m.enabled === false) { return '对方没开联邦更新（那台机器的设置页里打开）'; }
                if (m.relationLabel) {
                    if (m.relation === 'same' && m.delta && !m.delta.summaryMatch) {
                        return '同代码（摘要不同）';
                    }
                    return m.relationLabel;
                }
                const hubRev = this.fedHubCodeRev || this.fedHubCommit || '';
                const rev = this.remoteCodeRev(r);
                if (hubRev && rev) {
                    if (hubRev !== rev) { return '代码版本不同'; }
                    if (m.delta && !m.delta.summaryMatch) { return '同代码（摘要不同）'; }
                    return m.build && this.fedHubBuild && m.build !== this.fedHubBuild
                        ? '同代码（构建戳不同）' : '同代码';
                }
                if (m.build && this.fedHubBuild) {
                    if (m.build !== this.fedHubBuild) { return '构建号不同（代码版本未知）'; }
                    return m.delta && !m.delta.summaryMatch
                        ? '构建一致，摘要不同' : '构建号一致（代码版本未知）';
                }
                return '';
            },
            // 落后成员才显示「这次更新带给它什么」（本机当前版本的摘要）
            remoteDelta(r) {
                const m = this.fedBuilds[r.id];
                if (!this.fedUpdateInfo || !m || m.error) { return false; }
                const hubRev = this.fedHubCodeRev || this.fedHubCommit || '';
                const rev = this.remoteCodeRev(r);
                if (hubRev && rev) { return rev !== hubRev; }
                return !!m.build && m.build !== this.fedHubBuild;
            },
            urgencyLabel(u) {
                const labels = { critical: '紧要', normal: '常规', optional: '可缓' };
                return labels[u] || u || '';
            },
            async pushUpdate(r) {
                if (!r.id || this.fedUpdating[r.id]) { return; }
                const name = r.name || r.id;
                const what = this.fedUpdateInfo
                    ? '\n本次更新：' + this.fedUpdateInfo.title
                      + '（' + this.urgencyLabel(this.fedUpdateInfo.urgency)
                      + '；对方忙时会等空闲，critical 才打断）'
                    : '';
                const warning = summaryWarning(this.fedUpdateStale, this.fedUpdateReason);
                if (!confirm('把本机当前版本推给「' + name + '」？' + what
                             + (warning ? '\n警告：' + warning : '')
                             + '\n应用时那台机器网页会短暂中断（终端会话不断），失败会自动回滚。')) { return; }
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
            async pushUpdateAll() {
                if (this.fedUpdateAllBusy || !this.fedRemotes.length) { return; }
                const warning = summaryWarning(this.fedUpdateStale, this.fedUpdateReason);
                if (!confirm('把本机当前版本推送给全部可达且已开启联邦更新的成员？'
                             + (warning ? '\n警告：' + warning : '')
                             + '\n逐台执行，单台失败不阻断其它成员。')) { return; }
                this.fedUpdateAllBusy = true;
                this.fedUpdateAllMsg = '正在受理推送…';
                try {
                    const resp = await fetch('/api/settings/federation/update-all', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({}),
                    });
                    const d = await resp.json().catch(() => ({}));
                    if (!resp.ok) { throw new Error(d.error || ('HTTP ' + resp.status)); }
                    this.fedUpdateStale = d.hubUpdateStale === true;
                    this.fedUpdateReason = d.hubUpdateReason || '';
                    // 后台异步推送: 立即受理, 进度查 update-status 落盘状态
                    this.fedUpdateResults = [];
                    this.fedUpdateSkipped = [];
                    this.fedUpdateAllMsg = d.alreadyRunning
                        ? '已有推送任务在后台执行，进度见下方成员状态'
                        : '已受理，后台逐台推送中，进度见下方成员状态';
                    (d.members || []).forEach(id => this.pollUpdate(id));
                    this.loadUpdateStatus();
                } catch (err) {
                    this.fedUpdateAllMsg = '推送失败: ' + err.message;
                } finally {
                    this.fedUpdateAllBusy = false;
                }
            },
            async pollUpdate(id) {
                for (let i = 0; i < 40; i++) {
                    await new Promise(res => setTimeout(res, 3000));
                    try {
                        const r = await fetch('/api/settings/federation/update-status?id=' + encodeURIComponent(id));
                        const d = await r.json().catch(() => ({}));
                        const m = (d.members || [])[0];
                        if (!m) { continue; }
                        this.fedBuilds = Object.assign({}, this.fedBuilds, { [id]: m });
                        const verdict = pollVerdict(m, d.hubBuild);
                        this.fedUpdateMsg = Object.assign({}, this.fedUpdateMsg, { [id]: verdict.text });
                        if (verdict.terminal) { return; }
                    } catch (err) { /* 重启期间连不上属正常 */ }
                }
                this.fedUpdateMsg = Object.assign({}, this.fedUpdateMsg, { [id]: '轮询超时，刷新页面看结果' });
            }
            },
        };
    }

    if (typeof window !== 'undefined') {
        window.WPSettingsFederation = { mixin: mixin, summaryWarning: summaryWarning,
                                       nodeHealthText: nodeHealthText, deltaText: deltaText,
                                       pushResultText: pushResultText, pollVerdict: pollVerdict };
    }
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {summaryWarning, nodeHealthText, deltaText, pushResultText, pollVerdict};
    }
})();
