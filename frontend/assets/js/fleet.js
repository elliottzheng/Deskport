// 机群页 — 只渲染 hub 拉回来的成员摘要（服务端 modules/fleet.py）。
// 没有常驻轮询：页面开着每 30 秒调一次 /api/fleet，服务端按 60 秒节流，
// 所以多人同时看也只打一份网络。
const { createApp } = Vue;

createApp({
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
        fmtTime(ts) {
            if (!ts) { return ''; }
            const d = new Date(ts * 1000);
            const p = n => String(n).padStart(2, '0');
            return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
        },
        ageText(sec) {
            if (sec === null || sec === undefined) { return ''; }
            if (sec < 60) { return sec + ' 秒'; }
            if (sec < 3600) { return Math.floor(sec / 60) + ' 分钟'; }
            if (sec < 86400) { return Math.floor(sec / 3600) + ' 小时'; }
            return Math.floor(sec / 86400) + ' 天';
        },
        transportText(m) {
            if (m.transport === 'ws') { return 'WS'; }
            if (m.transport === 'local') { return '本机'; }
            return 'pull';
        },
        transportTitle(m) {
            if (m.transport === 'ws') { return '成员主动连 hub 的 WebSocket 反向通道'; }
            if (m.transport === 'local') { return 'hub 本机'; }
            return 'hub 主动拉取的旧通道（需成员入站可达）';
        },
        scopeText(m) {
            // scope 形状 (federation_ws.normalize_scope): {nodes, capabilities:
            // {tasks/exec/files: 档位, terminal/update: bool, apps: []}, actors}
            // 旧扁平 {exec: 'write'} 兼容。只展示开着的能力, 不渲染对象。
            const scope = m.scope || {};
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
        },
        canBrowseFiles(m) {
            // WS 成员无文件浏览通道 (file.* handler 未开放), files=false
            // 的 pull 成员也没开: 两种都不显示「浏览文件」误导入口
            return !!m.files && m.transport !== 'ws';
        },
        freeText(m) {
            const disk = (m.summary || {}).disk || {};
            if (!disk.totalBytes) { return '未知'; }
            const free = WPCommon.fmtSize(disk.freeBytes || 0);
            const total = WPCommon.fmtSize(disk.totalBytes);
            return free + ' 可用 / ' + total;
        },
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
