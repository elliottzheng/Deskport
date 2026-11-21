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
            // 无记忆目录时从根视图开始浏览 (盘符/根列表), 不再要求手打路径
            this.relayDir = localStorage.getItem('fmRelayDir:' + dest) || '/';
            this.relayDirs = [];
            this.relayError = '';
            this.relayOpen = true;
            this.relayListDirs();
        },
        onRelayDestChange() {
            this.relayDir = localStorage.getItem('fmRelayDir:' + this.relayDest) || '/';
            this.relayDirs = [];
            this.relayListDirs();
        },
        relayParentDir(dir) {
            // Windows 成员路径是反斜杠, Linux 成员是正斜杠, 两种都认;
            // 到盘符根 ('E:\\') 再上一级得到自身, 模板据此隐藏「上一级」
            const d = (dir === undefined ? this.relayDir : dir).replace(/[\\/]+$/, '');
            if (!d) { return ''; }
            const i = Math.max(d.lastIndexOf('/'), d.lastIndexOf('\\'));
            if (i < 0) { return '/'; }
            let parent = d.slice(0, i);
            if (/^[a-zA-Z]:$/.test(parent)) { parent += '\\'; }
            return parent || '/';
        },
        async relayListDirs() {
            const dir = this.relayDir;
            if (dir === '' || dir === null) { return; }
            this.relayBusy = true;
            try {
                // 列的是目标机器的目录, machine 参数必须给目标 (relayDest),
                // 不能用 fmUrl 挂当前浏览机器 —— 两者经常不是同一台
                let url = '/api/files?path=' + encodeURIComponent(dir);
                if (this.relayDest && this.relayDest !== 'local') {
                    url += '&machine=' + encodeURIComponent(this.relayDest);
                }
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
                const via = data.via === 'direct' ? '（直连）'
                    : (data.via === 'relay' ? '（经 hub 中转）' : '');
                this.toastMsg('已发送「' + this.relayName + '」到 '
                              + (this.relayDest === 'local' ? '本机' : this.relayDest)
                              + ':' + this.relayDir + via);
                this.relayOpen = false;
            } catch (err) {
                this.relayError = '发送失败: ' + err.message;
            } finally {
                this.relayBusy = false;
            }
        },

        // ---- 从机器拉取…（反向发送; 后端同端点, 方向由 src/dest 决定）----

        // destDir: 拉取落到哪个文件夹（工具栏传当前目录, 右键传所指文件夹）
        openRelayPull(destDir) {
            destDir = (destDir || '').trim();
            if (!destDir || destDir === '/') {
                this.toastMsg('请先进入一个具体文件夹再拉取');
                return;
            }
            // 源机器默认用上次的; 若恰好是目标自己则换一台
            let src = localStorage.getItem('fmRelayPullSrc') || '';
            if ((src || 'local') === (this.machine || 'local')
                || (src && !this.relayPullSrcOptions.some(m => m.id === src))) {
                src = (this.relayPullSrcOptions[0] || {}).id || '';
            }
            this.relayPullMachine = src;
            this.relayPullDestDir = destDir;
            this.relayPullSel = '';
            this.relayPullSelName = '';
            this.relayPullError = '';
            this.relayPullDir = localStorage.getItem('fmRelayPullDir:' + (src || 'local')) || '/';
            this.relayPullOpen = true;
            this.relayPullBrowse();
        },
        onRelayPullMachineChange() {
            const src = this.relayPullMachine;
            this.relayPullSel = '';
            this.relayPullSelName = '';
            this.relayPullDir = localStorage.getItem('fmRelayPullDir:' + (src || 'local')) || '/';
            this.relayPullBrowse();
        },
        // 列源机器的目录内容; 目标机器可能不是当前浏览机器, machine 参数要显式给源
        async relayPullBrowse() {
            const dir = this.relayPullDir;
            if (dir === '' || dir === null) { return; }
            this.relayPullBusy = true;
            try {
                let url = '/api/files?path=' + encodeURIComponent(dir);
                if (this.relayPullMachine) {
                    url += '&machine=' + encodeURIComponent(this.relayPullMachine);
                }
                const r = await fetch(url);
                const data = await r.json().catch(() => ({}));
                if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                this.relayPullDir = data.currentPath || dir;
                this.relayPullEntries = data.entries || [];
                localStorage.setItem('fmRelayPullDir:' + (this.relayPullMachine || 'local'),
                                     this.relayPullDir);
            } catch (err) {
                this.relayPullError = '读取源目录失败: ' + err.message;
            } finally {
                this.relayPullBusy = false;
            }
        },
        relayPickEntry(e) {
            if (e.type === 'folder' || e.type === 'drive') {
                this.relayPullSel = '';
                this.relayPullSelName = '';
                this.relayPullDir = e.path;
                this.relayPullBrowse();
                return;
            }
            this.relayPullSel = e.path;
            this.relayPullSelName = e.name;
        },
        async relayPullGo() {
            const dest = this.relayPullDestMachine;
            const src = this.relayPullMachine || 'local';
            if (src === dest) {
                this.relayPullError = '源与目标在同一台机器，请直接复制/粘贴';
                return;
            }
            if (this.relayPullBusy || !this.relayPullSel) { return; }
            this.relayPullBusy = true;
            this.relayPullError = '';
            try {
                const r = await fetch('/api/files/relay', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        srcMachine: src,
                        srcPath: this.relayPullSel,
                        destMachine: dest,
                        destDir: this.relayPullDestDir || this.currentPath,
                    }),
                });
                const data = await r.json().catch(() => ({}));
                if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                localStorage.setItem('fmRelayPullSrc', src);
                localStorage.setItem('fmRelayPullDir:' + src, this.relayPullDir);
                const via = data.via === 'direct' ? '（直连）'
                    : (data.via === 'relay' ? '（经 hub 中转）' : '');
                this.toastMsg('已从 ' + (src === 'local' ? '本机' : src)
                              + ' 拉取「' + this.relayPullSelName + '」到 '
                              + (dest === 'local' ? '本机' : dest) + ':'
                              + this.relayPullDestDir + via);
                this.relayPullOpen = false;
                // 拉进来的正是当前在看的目录: 刷新让它现身
                if (dest === (this.machine || 'local')
                    && this.loc !== 'inbox'
                    && this.relayPullDestDir === this.currentPath) {
                    this.refresh();
                }
            } catch (err) {
                this.relayPullError = '拉取失败: ' + err.message;
            } finally {
                this.relayPullBusy = false;
            }
        },
    },
};
