// 机群页 — 只渲染 hub 拉回来的成员摘要（服务端 modules/fleet.py）。
// 没有常驻轮询：页面开着每 30 秒调一次 /api/fleet，服务端按 60 秒节流，
// 所以多人同时看也只打一份网络。
// 展示判定抽成纯函数（scopeText/canBrowseFiles/磁盘/构建/legacy 合并等），
// 浏览器里经 Vue methods 调用，Node 下经 module.exports 给
// tests/js/fleet.test.mjs 原生单测（同 settings-federation.js 的模式）。
(function () {
    'use strict';

    function fmtPollTime(ts) {
        if (!ts) { return ''; }
        const d = new Date(ts * 1000);
        const p = n => String(n).padStart(2, '0');
        return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
    }
    function ageText(sec) {
        if (sec === null || sec === undefined) { return ''; }
        if (sec < 60) { return sec + ' 秒'; }
        if (sec < 3600) { return Math.floor(sec / 60) + ' 分钟'; }
        if (sec < 86400) { return Math.floor(sec / 3600) + ' 小时'; }
        return Math.floor(sec / 86400) + ' 天';
    }
    function transportText(m) {
        if (m && m.transport === 'ws') { return 'WS'; }
        if (m && m.transport === 'local') { return '本机'; }
        return 'pull';
    }
    function transportTitle(m) {
        if (m && m.transport === 'ws') { return '成员主动连 hub 的 WebSocket 反向通道'; }
        if (m && m.transport === 'local') { return 'hub 本机'; }
        return 'hub 主动拉取的旧通道（需成员入站可达）';
    }
    function scopeText(m) {
        // scope 形状 (federation_ws.normalize_scope): {nodes, capabilities:
        // {tasks/exec/files: 档位, terminal/update: bool, apps: []}, actors}
        // 旧扁平 {exec: 'write'} 兼容。只展示开着的能力, 不渲染对象。
        const scope = (m && m.scope) || {};
        const caps = (scope.capabilities && typeof scope.capabilities === 'object')
            ? scope.capabilities : scope;
        const parts = [];
        for (const k of ['tasks', 'exec', 'files']) {
            const v = caps[k];
            if (v && v !== 'none' && v !== 'off') { parts.push(k + '=' + v); }
        }
        for (const k of ['terminal', 'update']) {
            if (caps[k] === true) { parts.push(k); }
        }
        if (Array.isArray(caps.apps) && caps.apps.length) {
            parts.push('apps=' + caps.apps.join(','));
        }
        return parts.length ? ('共享 ' + parts.join(' ')) : '';
    }
    function canBrowseFiles(m) {
        // WS 成员无文件浏览通道 (file.* handler 未开放), files=false
        // 的 pull 成员也没开: 两种都不显示「浏览文件」误导入口
        return !!(m && m.files) && m.transport !== 'ws';
    }
    function freeText(m, fmtSize) {
        // fmtSize 默认取 common.js 的 WPCommon.fmtSize; 单测可注入。
        // 拿不到格式化函数时降级「未知」, 不让整页渲染崩掉。
        const disk = ((m && m.summary) || {}).disk || {};
        if (!disk.totalBytes) { return '未知'; }
        const fmt = fmtSize
            || (typeof WPCommon !== 'undefined' ? WPCommon.fmtSize : null);
        if (!fmt) { return '未知'; }
        return fmt(disk.freeBytes || 0) + ' 可用 / ' + fmt(disk.totalBytes);
    }
    function buildView(m, hubBuild) {
        // 与 fleet.html 构建行同口径: WS 成员没报 build 就整行不显示
        // (不拿「未知」占位), pull/local 没报则显示「未知」;
        // 报了 build 才给与本机一致/不一致判定。
        const build = ((m && m.summary) || {}).build || '';
        const show = !!(m && m.ok && (build || m.transport !== 'ws'));
        const stale = !!(build && build !== hubBuild);
        return {
            show: show,
            text: build || '未知',
            stale: stale,
            verdict: !build ? '' : (stale ? '与本机不一致' : '与本机一致'),
        };
    }
    function diskView(m, fmtSize) {
        // 与 fleet.html 磁盘行同口径: WS 成员没报 disk 整行不显示,
        // pull/local 没报显示「未知」+ 在跑任务数。
        const summary = (m && m.summary) || {};
        return {
            show: !!(m && m.ok && (summary.disk || m.transport !== 'ws')),
            text: freeText(m, fmtSize),
            runningTasks: summary.runningTasks || 0,
        };
    }
    function legacyText(m) {
        // 同名旧 pull 条目被服务端合并进 WS 行后 (modules/fleet.py),
        // 行尾标注被合并的旧条目 id; 没有 legacy 就不显示。
        // 同名 WS 成员本身不合并, 各自一行 (key=m.id), 这里只管标注。
        const legacy = (m && m.legacy) || [];
        if (!legacy.length) { return ''; }
        return '旧 pull 条目 ' + legacy.map(x => x.id).join(', ') + ' 已合并';
    }

    const api = {
        fmtPollTime: fmtPollTime, ageText: ageText,
        transportText: transportText, transportTitle: transportTitle,
        scopeText: scopeText, canBrowseFiles: canBrowseFiles,
        freeText: freeText, buildView: buildView, diskView: diskView,
        legacyText: legacyText,
    };
    if (typeof window !== 'undefined') { window.WPFleet = api; }
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
    if (typeof Vue === 'undefined') { return; }  // Node 单测只取纯函数

    Vue.createApp({
        data() {
            return {
                machines: [],
                hubBuild: '',
                polledAt: 0,
                pollSeconds: 60,
                busy: false,
                error: '',
                timer: null,
            };
        },
        mounted() {
            this.load(false);
            this.timer = setInterval(() => this.load(false), 30000);
        },
        beforeUnmount() {
            if (this.timer) { clearInterval(this.timer); }
        },
        methods: {
            fmtPollTime: fmtPollTime,
            ageText: ageText,
            transportText: transportText,
            transportTitle: transportTitle,
            scopeText: scopeText,
            canBrowseFiles: canBrowseFiles,
            freeText: freeText,
            buildView(m) { return buildView(m, this.hubBuild); },
            diskView: diskView,
            legacyText: legacyText,
            async load(force) {
                if (this.busy) { return; }
                this.busy = true;
                this.error = '';
                try {
                    const url = force ? '/api/fleet/refresh' : '/api/fleet';
                    const r = await fetch(url, force ? { method: 'POST' } : undefined);
                    const data = await r.json().catch(() => ({}));
                    if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                    this.machines = data.machines || [];
                    this.hubBuild = data.hubBuild || '';
                    this.polledAt = data.polledAt || 0;
                    this.pollSeconds = data.pollSeconds || 60;
                } catch (err) {
                    this.error = '加载失败: ' + err.message;
                } finally {
                    this.busy = false;
                }
            },
            refresh(force) {
                return this.load(force);
            },
        },
    }).mount('#app');
})();
