// 文件页「发送到…」— 跨机文件发送（hub 中转）。
// 目标 = 本机或任一联邦成员；文件夹选择带记忆（按目标机器分别记）。
// 服务端契约见 modules/files_relay.py（POST /api/files/relay）。
window.FilesMethodsRelay = {
    data() {
        return {
            relayOpen: false,
            relayName: '',
            relaySrcPath: '',
            relaySrcMachine: 'local',
            relayDest: 'local',
            relayDir: '',
            relayDirs: [],
            relayBusy: false,
            relayError: '',
        };
    },
    methods: {
        openRelaySend(entry) {
            const srcPath = entry.path || '';
            if (!srcPath || entry.type === 'folder' || entry.type === 'drive') {
                this.toastMsg('发送到… 目前仅支持单个文件（文件夹请先压缩）');
                return;
            }
            this.relayName = entry.name || srcPath.split(/[\/]/).pop();
            this.relaySrcPath = srcPath;
            this.relaySrcMachine = this.machine || 'local';
            let dest = localStorage.getItem('fmRelayDest') || 'local';
            if (dest === this.relaySrcMachine) {
                dest = (this.machines.find(m => m.id !== this.relaySrcMachine) || {}).id || 'local';
            }
            this.relayDest = dest;
            this.relayDir = localStorage.getItem('fmRelayDir:' + dest) || '';
            this.relayDirs = [];
            this.relayError = '';
            this.relayOpen = true;
            this.relayListDirs();
        },
        onRelayDestChange() {
            this.relayDir = localStorage.getItem('fmRelayDir:' + this.relayDest) || '';
            this.relayDirs = [];
            this.relayListDirs();
        },
        relayParentDir() {
            const d = this.relayDir.replace(/\/+$/, '');
            const i = d.lastIndexOf('/');
            if (i <= 0) { return d === '' ? '' : '/'; }
            return d.slice(0, i) || '/';
        },
        async relayListDirs() {
            const dir = this.relayDir;
            if (dir === '' || dir === null) { return; }
            this.relayBusy = true;
            try {
                const url = this.fmUrl('/api/files?path=' + encodeURIComponent(dir));
                const r = await fetch(url);
                const data = await r.json().catch(() => ({}));
                if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                this.relayDir = data.currentPath || dir;
                this.relayDirs = (data.entries || [])
                    .filter(e => e.type === 'folder' || e.type === 'drive')
                    .map(e => ({ name: e.name, path: e.path }));
                localStorage.setItem('fmRelayDir:' + this.relayDest, this.relayDir);
            } catch (err) {
                this.relayError = '读取目标目录失败: ' + err.message;
            } finally {
                this.relayBusy = false;
            }
        },
        async relaySend() {
            if (this.relayBusy || !this.relayDir) { return; }
            if (this.relayDest === this.relaySrcMachine) {
                this.relayError = '源与目标在同一台机器，请直接复制/粘贴';
                return;
            }
            this.relayBusy = true;
            this.relayError = '';
            try {
                const r = await fetch('/api/files/relay', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        srcMachine: this.relaySrcMachine,
                        srcPath: this.relaySrcPath,
                        destMachine: this.relayDest,
                        destDir: this.relayDir,
                    }),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                localStorage.setItem('fmRelayDest', this.relayDest);
                localStorage.setItem('fmRelayDir:' + this.relayDest, this.relayDir);
                this.toastMsg('已发送「' + this.relayName + '」到 '
                              + (this.relayDest === 'local' ? '本机' : this.relayDest)
                              + ':' + this.relayDir);
                this.relayOpen = false;
            } catch (err) {
                this.relayError = '发送失败: ' + err.message;
            } finally {
                this.relayBusy = false;
            }
        },
    },
};
