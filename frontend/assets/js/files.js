// 文件管理页 — 资源管理器式 (桌面) / 文件管理器式 (移动端)
// 方法按领域拆到 files-methods-*.js，本文件只做装配。
const { createApp } = Vue;

createApp({
    data() {
        return {
            entries: [],
            currentPath: _initialPath(),
            parentPath: null,
            pins: [],
            drivesCache: [],
            loading: false,
            busy: false,
            busyZip: false,
            error: '',
            useTempDir: false,
            executeAfter: false,

            // 联邦成员浏览: machine 为空串 = 本机; 写能力随中枢的
            // filesWrite 走 (见 writable), 切换即重置导航
            machines: [],
            machine: _initialMachine(),
            relayOpen: false,
            relayName: '',
            relayIsFolder: false,
            relaySrcPath: '',
            relaySrcMachine: 'local',
            relayDest: 'local',
            relayDir: '',
            relayDirs: [],
            relayBusy: false,
            relayError: '',
            // 传输失败清单（文件夹发送/拖拽文件夹上传共用，见 files-relay-ui.js）
            tFailOpen: false,
            tFailTitle: '',
            tFailItems: [],
            tFailBusy: false,
            // 「从机器拉取…」: 反向发送, dest 恒为当前浏览位置
            relayPullOpen: false,
            relayPullMachine: '',      // 源机器 (''=本机); 与当前机器相同会被拒
            relayPullDestDir: '',      // 拉取落点 (打开时固定为当前/所指文件夹)
            relayPullDir: '',          // 正在浏览的源目录
            relayPullEntries: [],
            relayPullSel: '',          // 选中的源文件路径
            relayPullSelName: '',
            relayPullBusy: false,
            relayPullError: '',
            machineOffline: false,
          searchActive: false,   // L2: 搜索结果模式
        searchTruncated: false,
        dragOver: false,
        searchQuery: '',

            selected: {},          // { path: entry }
            anchorIdx: null,
            selMode: false,        // 移动端多选模式 (长按进入)

            backStack: [],
            fwdStack: [],

            sortKey: 'name',
            sortDir: 1,
            viewMode: localStorage.getItem(FM_VIEW_KEY) || 'details',
            showHidden: localStorage.getItem(FM_HIDDEN_KEY) === '1',
            navCollapsed: localStorage.getItem(FM_NAV_KEY) === '1',

            addressEditing: false,
            addressInput: '',
            addressLongPress: false,   // 长按复制后吞掉合成 click
            addressPressTimer: null,
            addressPressXY: null,
            isMobile: window.matchMedia('(hover: none) and (pointer: coarse)').matches,
            narrow: window.matchMedia('(max-width: 640px)').matches,   // M2: 窄屏面包屑折叠
            crumbJumpOpen: false,      // M2: 「…」上级跳转弹层

            nameModal: false,
            nameMode: 'new-folder',   // new-folder | rename
            nameTarget: null,          // rename 的原路径
            nameValue: '',
            nameError: '',
            propsTarget: null,
            actionTarget: null,
            confirmDelete: false,

            ctxMenu: null,             // {x, y, entry}
            touchTimer: null,
            touchStartPos: null,
            longPressFired: false,     // 长按已触发: 吞掉随后的合成 click
            suppressClick: false,
            blankSheet: false,         // 移动端空白处长按的目录菜单
            blankOpenedAt: 0,          // 长按后浏览器会补一个 click, 用它挡住遮罩自关

            toast: '',
            toastTimer: null,
            previewTarget: null,
            previewMode: '',
            previewIsMd: false,
            previewMdHtml: '',
            previewFullscreen: false,
            previewShownSrc: '',
            previewFullSrc: '',
            previewContent: '',
            previewTruncated: false,
            previewSaved: false,
            previewError: '',
            previewLossy: false,
            previewEncoding: 'utf-8',
            previewMtime: 0,
            previewSha256: '',
            clipboard: null,   // {mode: 'copy'|'move', paths: []}
            marquee: { show: false },
            compressTargets: null,
            mobileNav: false,

            sshHosts: [],
            uploadOpen: false,
            uploadPaths: [],
            uploadHostId: '',
            uploadRemoteDir: '',
            uploadBusy: false,
            uploadError: '',
            uploadPins: [],
            uploadPickerOpen: false,
            uploadPickerPath: '.',
            uploadPickerParent: '',
            uploadPickerEntries: [],
            uploadPickerError: '',
            uploadPickerLoading: false,

            loc: _initialLoc(),
            inboxTotal: 0,
            inboxEnabled: true,
            inboxSource: 'all',
            inboxKind: 'all',

            aiOpen: false,
            aiEntries: [],
            aiTask: '',
            aiNote: '',
            aiPlan: null,
            aiPlanLoading: false,
            aiDest: '',
            aiDestMode: 'new',
            aiDirect: false,
            aiDirectPath: '',
            aiCreating: false,
            aiError: '',
            aiTimer: null,
            aiSeq: 0,
            aiPickerOpen: false,
            aiPickerRoots: [],
            aiPickerPath: '',
            aiPickerEntries: [],
            aiCfg: null,
        };
    },
    computed: {
        drives() { return this.drivesCache; },
        quickList() { return this.pins; },
        isRemote() { return !!this.machine; },
        // 当前浏览位置能不能写: 本机恒可写; 成员看中枢开的 filesWrite
        // (成员自己的 federationRoots 还会二次判定落点, 越界仍是 403)
        writable() {
            if (!this.machine) { return true; }
            const m = this.machines.find(x => x.id === this.machine);
            return !!(m && m.filesWrite);
        },
        machineName() {
            const m = this.machines.find(x => x.id === this.machine);
            return m ? m.name : (this.machine || '本机');
        },
        // 「此电脑」根视图没有真实目录, 后端会以 400 拒绝; 提前禁用并说明,
        // 而不是让用户选完文件才看到"无效的保存目录"
        canUpload() {
            return !!this.currentPath && this.currentPath !== '/' && this.loc !== 'inbox';
        },
        visibleEntries() {
            let list = this.entries;
            if (!this.showHidden) {
                list = list.filter(e => !e.hidden && !e.system);
            }
            if (this.searchMode) {
                const q = this.searchQuery.toLowerCase();
                list = list.filter(e => e.name.toLowerCase().includes(q));
            }
            if (this.loc === 'inbox') {
                if (this.inboxSource !== 'all') {
                    list = list.filter(e => (e.source || '其他') === this.inboxSource);
                }
                if (this.inboxKind !== 'all') {
                    list = list.filter(e => (e.kind || 'other') === this.inboxKind);
                }
            }
            const dir = this.sortDir;
            const key = this.sortKey;
            return list.slice().sort((a, b) => {
                if (a.type !== b.type) { return a.type === 'folder' || a.type === 'drive' ? -1 : 1; }
                let r = 0;
                if (key === 'name') { r = a.name.toLowerCase().localeCompare(b.name.toLowerCase(), 'zh-CN'); }
                else if (key === 'size') { r = a.size - b.size; }
                else if (key === 'mtime') { r = a.mtime - b.mtime; }
                else if (key === 'type') {
                    const ea = a.name.includes('.') ? a.name.split('.').pop().toLowerCase() : '';
                    const eb = b.name.includes('.') ? b.name.split('.').pop().toLowerCase() : '';
                    r = ea.localeCompare(eb);
                }
                return r * dir;
            });
        },
        inboxSourceOptions() {
            const map = {};
            this.entries.forEach(e => { const s = e.source || '其他'; map[s] = (map[s] || 0) + 1; });
            const out = [{ value: 'all', label: '全部', count: this.entries.length }];
            Object.keys(map).sort((a, b) => map[b] - map[a])
                .forEach(s => out.push({ value: s, label: s, count: map[s] }));
            return out;
        },
        inboxKindOptions() {
            const labels = { image: '图片', pdf: 'PDF', doc: '文档', sheet: '表格',
                             slide: '演示', archive: '压缩包', media: '音视频', other: '其他' };
            const map = {};
            this.entries.forEach(e => { const k = e.kind || 'other'; map[k] = (map[k] || 0) + 1; });
            const out = [{ value: 'all', label: '全部', count: this.entries.length }];
            ['image', 'pdf', 'doc', 'sheet', 'slide', 'archive', 'media', 'other'].forEach(k => {
                if (map[k]) { out.push({ value: k, label: labels[k], count: map[k] }); }
            });
            return out;
        },
        selectedPaths() {
            return Object.keys(this.selected);
        },
        selCount() { return this.selectedPaths.length; },
        selectedSize() {
            return this.selectedPaths.reduce((sum, p) => sum + (this.selected[p] ? this.selected[p].size : 0), 0);
        },
        crumbs() {
            if (this.loc === 'inbox') { return [{ label: '收件箱', path: '/files?loc=inbox' }]; }
            const rootLabel = this.machine ? this.machineName : '此电脑';
            const p = this.currentPath || '/';
            if (p === '/') { return [{ label: rootLabel, path: '/' }]; }
            const parts = p.split('\\').filter(Boolean);
            const crumbs = [{ label: rootLabel, path: '/' }];
            let acc = '';
            parts.forEach((seg, i) => {
                acc = i === 0 ? seg + '\\' : acc + seg + '\\';
                crumbs.push({ label: seg, path: acc });
            });
            return crumbs;
        },
        canExtract() {
            if (this.selCount !== 1) { return false; }
            return this.isArchivePath(this.selectedPaths[0]);
        },
        // 拉取: dest 恒为当前浏览位置
        relayPullDestMachine() { return this.machine || 'local'; },
        relayPullDestLabel() { return this.machine ? this.machineName : '本机'; },
        relayPullSrcOptions() {
            return this.machines.filter(m => m.id !== this.relayPullDestMachine);
        },
        searchMode() { return this.searchActive; },   // L2
        aiDestPreview() {
            if (!this.aiDest) { return ''; }
            if (this.aiDestMode === 'existing') { return this.aiDest; }
            const d = new Date();
            const p = n => String(n).padStart(2, '0');
            const today = d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
            return this.aiDest.replace(/[\\/]+$/, '') + '\\' + today + ' ' + (this.aiTask || '未命名任务');
        },
        aiCanUp() {
            return !!this.aiPickerPath &&
                !(this.aiPickerRoots || []).some(r => r.toLowerCase() === this.aiPickerPath.toLowerCase());
        },
    },
    watch: {
        aiTask() {
            if (this.aiOpen && !this.aiDirect) { this.scheduleAIPlan(); }
        },
        // 路径一变就收起「…」跳转弹层, 避免留着指向旧层级
        currentPath() { this.crumbJumpOpen = false; },
    },
    methods: Object.assign({},
        window.FilesMethodsCore,
        window.FilesMethodsSelect,
        window.FilesMethodsOps,
        window.FilesMethodsUi,
        window.FilesMethodsAi,
        window.FilesMethodsRelay.methods),
    mounted() {
        // 地址栏编辑失焦即提交 (enter 已绑定)
        if (this.loc === 'inbox') { this.openInbox(); } else { this.refresh(); }
        // 侧栏「此电脑」独立加载, 收件箱模式下也要能直接跳回磁盘;
        // 成员模式下这里列的是成员的盘符
        fetch(this.fmUrl('/api/files?path=%2F')).then(r => r.json())
            .then(d => { if (d && d.entries) { this.drivesCache = d.entries; } })
            .catch(() => {});
        fetch('/api/files/pins').then(r => r.json()).then(d => { this.pins = d.pins || []; }).catch(() => {});
        this.loadMachines();
        // 浏览器退出全屏 (Esc) 时同步按钮文案
        document.addEventListener('fullscreenchange', () => { this.syncFullscreenFlag(); });
        // 反馈 7a093382: 菜单自身内部滚动 (滚轮/拖动滚动条) 不收起;
        // 只有菜单外的滚动才关 (捕获阶段拿到所有 scroll, target 即发生滚动的元素)
        window.addEventListener('scroll', (ev) => {
            const menu = this.$refs.ctxMenu;
            if (menu && ev.target && menu.contains(ev.target)) { return; }
            this.ctxMenu = null;
        }, true);
        window.addEventListener('resize', () => { this.ctxMenu = null; });

        // 键盘快捷键 (输入框聚焦时跳过)
        document.addEventListener('keydown', (e) => {
            const tag = (e.target.tagName || '').toLowerCase();
            if (tag === 'input' || tag === 'textarea' || this.nameModal) { return; }
            if (e.key === 'F5') { e.preventDefault(); this.refresh(); }
            else if (e.key === 'Delete') { this.deleteSelected(); }
            else if (e.key === 'F2') { this.startRename(); }
            else if (e.key === 'Escape') { this.clearSelection(); this.ctxMenu = null; }
            else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') {
                e.preventDefault();
                this.selectAll();
            }
        });
        // 点击空白关闭右键菜单；点菜单自身（含拖动滚动条）不关——
        // 菜单项的动作各自 ctxAction 时会关（反馈 7a093382）
        document.addEventListener('click', (ev) => {
            const menu = this.$refs.ctxMenu;
            if (menu && ev.target instanceof Node && menu.contains(ev.target)) { return; }
            this.ctxMenu = null;
        });
        window.addEventListener('resize', () => {
            this.isMobile = window.matchMedia('(hover: none) and (pointer: coarse)').matches;
            this.narrow = window.matchMedia('(max-width: 640px)').matches;
            if (!this.narrow) { this.crumbJumpOpen = false; }
        });
    },
}).mount('#app');
