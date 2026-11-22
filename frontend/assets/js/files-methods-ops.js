// 自动拆分自 files.js：FilesMethodsOps

// 拖拽文件夹上传的单批保护（与 relay 文件夹发送同一组上限：超限明确报错）
const FM_DROP_MAX_FILES = 2000;
const FM_DROP_MAX_BYTES = 2 * 1024 * 1024 * 1024;

window.FilesMethodsOps = {
        async deletePaths(paths) {
            if (!this.writable) { this.toastMsg('成员未开写权限，暂不支持删除'); return; }
            if (!paths.length) { return; }
            try {
                const r = await fetch(this.fmUrl('/api/files/recycle-delete'), {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ paths: paths }),
                });
                const data = await r.json();
                if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                this.toastMsg('已移入回收站 (' + paths.length + ' 项)');
                this.clearSelection();
                await this.refresh();
            } catch (err) {
                this.toastMsg('删除失败: ' + err.message);
            }
        },
        deleteSelected() {
            if (!this.selCount) { return; }
            return this.deletePaths(this.selectedPaths);
        },
        downloadPaths(paths) {
            if (this.machine) {
                // 打包 ZIP 要在那台机器上落临时文件, 联邦白名单不转 /api/files/zip;
                // 成员模式只放单个文件下载
                const one = paths.length === 1
                    ? this.entries.find(e => e.path === paths[0]) : null;
                if (!one || one.type !== 'file') {
                    this.toastMsg('成员模式暂只支持单个文件下载');
                    return;
                }
                this.doDownloadOne(paths[0]);
                return;
            }
            if (paths.length === 1) {
                const entry = this.entries.find(e => e.path === paths[0]);
                if (entry && entry.type === 'file') {
                    // 移动端/PWA 里 window.open 下载附件会被拦或打开空白页, 统一用 <a download>
                    this.doDownloadOne(paths[0]);
                    return;
                }
            }
            // 大文件夹打包走隐藏表单 POST：浏览器原生流式落盘。
            // 旧实现 fetch 后 r.blob() 整包缓冲——1.3GB 的文件夹在手机上先把
            // 内存撑爆才弹下载，主人 11-17 报「下载文件夹 zip 不起作用」
            // （服务端日志同时刻 200，是客户端缓冲败）。表单提交不占内存，
            // Content-Disposition 的文件名也自动生效
            this.busyZip = true;
            this.toastMsg('打包中…大文件夹可能要几分钟，开始下载前请勿离开本页');
            let frame = document.getElementById('zip-download-frame');
            if (!frame) {
                frame = document.createElement('iframe');
                frame.id = 'zip-download-frame';
                frame.name = 'zip-download-frame';
                frame.hidden = true;
                document.body.appendChild(frame);
            }
            let form = document.getElementById('zip-download-form');
            if (!form) {
                form = document.createElement('form');
                form.id = 'zip-download-form';
                form.method = 'POST';
                form.action = '/api/files/zip';
                form.target = 'zip-download-frame';
                form.style.display = 'none';
                document.body.appendChild(form);
            }
            form.innerHTML = '';
            paths.forEach(p => {
                const input = document.createElement('input');
                input.type = 'hidden';
                input.name = 'paths';
                input.value = p;
                form.appendChild(input);
            });
            // 错误处理：失败时服务端回 JSON，iframe 导航到它（同源可读，
            // body 以 { 开头即解析出 error toast）；成功是附件下载，iframe
            // 不导航——首建时的 about:blank load 就是"提交被接受"信号，
            // 顺手把 busyZip 复位（完成时刻只有浏览器知道）
            frame.onload = () => {
                let errText = '';
                try {
                    const doc = frame.contentDocument;
                    const text = doc && doc.body ? (doc.body.innerText || '') : '';
                    if (text.trim().slice(0, 1) === '{') {
                        errText = (JSON.parse(text).error) || '服务端拒绝打包';
                    }
                } catch (e) { /* 读不到：附件下载没导航 iframe，按成功 */ }
                this.busyZip = false;
                if (errText) { this.toastMsg('打包下载失败: ' + errText); }
            };
            form.submit();
        },
        downloadSelected() {
            if (this.selCount) { return this.downloadPaths(this.selectedPaths); }
        },
        doDownloadOne(path) {
            const a = document.createElement('a');
            a.href = this.fmUrl('/api/files/download?path=' + encodeURIComponent(path));
            a.download = '';
            document.body.appendChild(a);
            a.click();
            a.remove();
            if (this.isMobile) { this.toastMsg('开始下载…'); }
        },
        async doStart(path) {
            if (this.machine) { this.toastMsg('成员端不开放启动，请登到那台机器运行'); return; }
            try {
                const r = await fetch('/api/files/start', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ path: path }),
                });
                const data = await r.json();
                this.toastMsg(r.ok ? '已启动' : '启动失败: ' + data.error);
            } catch (err) {
                this.toastMsg('启动失败: ' + err.message);
            }
        },

        // ---- 上传 ----
        pickLocalFile() { this.$refs.fileInput.click(); },
        async uploadLocal(ev) {
            const files = Array.from(ev.target.files || []);
            ev.target.value = '';
            if (!files.length) { return; }
            if (!this.writable) { this.toastMsg('成员未开写权限，暂不支持上传'); return; }
            // 「此电脑」根视图没有真实目录, 后端会 400; 这里提前说明, 别让用户
            // 选完文件才看到一句"无效的保存目录"
            if (!this.canUpload) {
                this.toastMsg('请先进入某个磁盘或文件夹再上传');
                return;
            }
            const box = WPCommon.uploadBox, post = WPCommon.postProgress;
            const saveDir = this.useTempDir ? '' : this.currentPath;
            const federated = this.isRemote;   // 联邦上传不接受临时目录/顺手上传后执行
            this.busy = true;
            box.open('上传文件');
            let okCount = 0;
            const failed = [];
            for (let i = 0; i < files.length; i++) {
                const file = files[i];
                const label = files.length > 1
                    ? (i + 1) + '/' + files.length + ' · ' + WPCommon.fmtSize(file.size)
                    : WPCommon.fmtSize(file.size);
                box.progress({ file: file.name, label: label, percent: 0 });
                try {
                    const fd = new FormData();
                    fd.append('file', file);
                    fd.append('path', federated ? this.currentPath : saveDir);
                    fd.append('execute', !federated && this.executeAfter ? 'true' : 'false');
                    fd.append('tempdir', !federated && this.useTempDir ? 'true' : 'false');
                    const data = await post(this.fmUrl('/api/files/upload'), fd, function (loaded, total) {
                        box.progress({ file: file.name, label: label,
                                       percent: Math.round(loaded / total * 100) });
                    });
                    okCount += 1;
                    box.progress({ file: file.name, label: label, percent: 100 });
                    if (data.warn) { this.toastMsg(data.warn); }
                } catch (err) {
                    failed.push(file.name + ': ' + err.message);
                    box.progress({ file: file.name, label: label, percent: 100 });
                }
            }
            this.busy = false;
            if (failed.length) {
                box.finish(false, '上传失败 ' + failed.length + ' 个');
                this.toastMsg('上传失败: ' + failed[0]);
            } else {
                box.finish(true, '已上传 ' + okCount + ' 个文件');
            }
            await this.refresh();
        },

        // ---- L2: 解压 / 压缩 / 搜索 / 拖拽上传 ----
        isArchivePath(path) {
            const lower = (path || '').toLowerCase();
            return ['.zip', '.tar.gz', '.tgz', '.tar.bz2', '.tar.xz', '.tar']
                .some(ext => lower.endsWith(ext));
        },
        async startExtract() {
            if (!this.canExtract) { return; }
            await this.extractPaths(this.selectedPaths);
        },
        async extractPaths(paths) {
            if (!paths.length) { return; }
            if (this.machine) { this.toastMsg('成员端不开放解压，请登到那台机器操作'); return; }
            this.busy = true;
            try {
                const r = await fetch('/api/files/extract', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ archivePath: paths[0] }),
                });
                const data = await r.json();
                if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
                this.toastMsg('已解压 ' + data.count + ' 项');
                await this.refresh();
            } catch (err) {
                this.toastMsg('解压失败: ' + err.message);
            } finally {
                this.busy = false;
            }
        },
        startCompress() {
            if (!this.selCount) { return; }
            this.startCompressPaths(this.selectedPaths);
        },
        startCompressPaths(paths) {
            if (!paths.length) { return; }
            this.compressTargets = paths;
            this.nameMode = 'compress';
            this.nameTarget = this.currentPath;
            this.nameValue = 'archive';
            this.nameError = '';
            this.nameModal = true;
        this.$nextTick(() => { const el = this.$refs.nameInput; if (el) { el.select(); } });
    },
    async startSearch() {
        const q = this.searchQuery.trim();
        if (!q) { await this.closeSearch(); return; }
        if (this.loc === 'inbox') {
            this.searchActive = true;      // 收件箱本地过滤
            this.clearSelection();
            return;
        }
        this.loading = true;
        try {
            const r = await fetch(this.fmUrl('/api/files/search?path=' + encodeURIComponent(this.currentPath)
                + '&q=' + encodeURIComponent(q)));
            const data = await r.json();
            this.entries = data.results;
            this.searchActive = true;
            this.searchTruncated = !!data.truncated;
            this.clearSelection();
        } catch (err) {
            this.toastMsg('搜索失败: ' + err.message);
        } finally {
            this.loading = false;
        }
    },
    async closeSearch() {
        this.searchActive = false;
        this.searchQuery = '';
        await this.refresh();
    },
    async dropUpload(ev) {
        this.dragOver = false;
        const dt = ev.dataTransfer;
        // items 必须在 await 之前同步取（drop 事件结束后 DataTransfer 即清空）；
        // 只有拖入了目录才走文件夹流程，纯文件拖拽行为保持不变
        const entries = [];
        if (dt && dt.items && window.DataTransferItem
                && DataTransferItem.prototype.webkitGetAsEntry) {
            for (const it of Array.from(dt.items)) {
                const entry = it.webkitGetAsEntry();
                if (entry) { entries.push(entry); }
            }
        }
        if (entries.some(e => e.isDirectory)) {
            await this.dropUploadEntries(entries);
            return;
        }
        const files = Array.from((dt && dt.files) || []);
        if (!files.length) { return; }
        if (!this.writable) {
            this.toastMsg('成员未开写权限，暂不支持上传');
            return;
        }
        if (!this.canUpload) {
            this.toastMsg('请先进入某个磁盘或文件夹再上传');
            return;
        }
        const box = WPCommon.uploadBox, post = WPCommon.postProgress;
        this.busy = true;
        box.open('拖入上传');
        let okCount = 0;
        const failed = [];
        for (let i = 0; i < files.length; i++) {
            const file = files[i];
            const label = files.length > 1
                ? (i + 1) + '/' + files.length + ' · ' + WPCommon.fmtSize(file.size)
                : WPCommon.fmtSize(file.size);
            box.progress({ file: file.name, label: label, percent: 0 });
            try {
                const fd = new FormData();
                fd.append('file', file);
                fd.append('path', this.useTempDir && !this.isRemote ? '' : this.currentPath);
                const data = await post(this.fmUrl('/api/files/upload'), fd, function (loaded, total) {
                    box.progress({ file: file.name, label: label,
                                   percent: Math.round(loaded / total * 100) });
                });
                okCount += 1;
                box.progress({ file: file.name, label: label, percent: 100 });
                if (data.warn) { this.toastMsg(data.warn); }
            } catch (err) {
                failed.push(file.name + ': ' + err.message);
                box.progress({ file: file.name, label: label, percent: 100 });
            }
        }
        this.busy = false;
        if (failed.length) {
            box.finish(false, '拖入上传失败 ' + failed.length + ' 个');
            this.toastMsg('拖入上传失败: ' + failed[0]);
        } else {
            box.finish(true, '已上传 ' + okCount + ' 个文件');
        }
        await this.refresh();
    },

    // ---- 拖拽文件夹上传（D2）: webkitGetAsEntry 递归遍历 + 逐文件上传 ----

    fmReadDropDir(reader) {
        // readEntries 每次最多回一批（Chrome 实测 100 条），必须读到空数组为止
        return new Promise((resolve, reject) => {
            const all = [];
            const step = () => reader.readEntries(batch => {
                if (!batch.length) { resolve(all); return; }
                for (const e of batch) { all.push(e); }
                step();
            }, reject);
            step();
        });
    },
    async fmWalkDropEntry(entry, prefix, out) {
        if (entry.isFile) {
            const file = await new Promise((res, rej) => entry.file(res, rej));
            out.files.push({ file: file, rel: prefix + entry.name,
                             dir: prefix ? prefix.slice(0, -1) : '' });
            return;
        }
        if (!entry.isDirectory) { return; }
        const sub = prefix + entry.name + '/';
        out.dirs.push(sub.slice(0, -1));
        const children = await this.fmReadDropDir(entry.createReader());
        for (const child of children) {
            await this.fmWalkDropEntry(child, sub, out);
        }
    },
    async dropUploadEntries(entries) {
        if (!this.writable) {
            this.toastMsg('成员未开写权限，暂不支持上传');
            return;
        }
        if (!this.canUpload) {
            this.toastMsg('请先进入某个磁盘或文件夹再上传');
            return;
        }
        const out = { files: [], dirs: [] };
        try {
            for (const entry of entries) {
                await this.fmWalkDropEntry(entry, '', out);
            }
        } catch (err) {
            this.toastMsg('读取拖入内容失败: ' + err.message);
            return;
        }
        if (out.files.length > FM_DROP_MAX_FILES) {
            this.toastMsg('拖入 ' + out.files.length + ' 个文件，超过单批上限 '
                          + FM_DROP_MAX_FILES + '，请分批上传或先压缩');
            return;
        }
        const totalBytes = out.files.reduce((sum, f) => sum + (f.file.size || 0), 0);
        if (totalBytes > FM_DROP_MAX_BYTES) {
            this.toastMsg('拖入内容共 ' + WPCommon.fmtSize(totalBytes)
                          + '，超过单批上限 2GB，请分批上传或先压缩');
            return;
        }
        const box = WPCommon.uploadBox;
        this.busy = true;
        box.open('拖入上传（含文件夹）');
        // 先按相对路径建目录（空目录也建，D3 前端侧），再逐文件上传
        try {
            for (const d of out.dirs.slice().sort()) {
                await this.fmEnsureRelDir(d);
            }
        } catch (err) {
            this.busy = false;
            box.finish(false, '创建目录失败: ' + err.message);
            return;
        }
        let okCount = 0;
        const failed = [];
        for (let i = 0; i < out.files.length; i++) {
            const item = out.files[i];
            const label = (i + 1) + '/' + out.files.length + ' · '
                + WPCommon.fmtSize(item.file.size);
            box.progress({ file: item.rel, label: label, percent: 0 });
            try {
                await this.fmUploadOneTo(item.file, this.fmDirUnderCurrent(item.dir),
                                         item.rel, label, box);
                okCount += 1;
                box.progress({ file: item.rel, label: label, percent: 100 });
            } catch (err) {
                failed.push({ name: item.rel, error: err.message,
                              retry: { file: item.file,
                                       dir: this.fmDirUnderCurrent(item.dir) } });
                box.progress({ file: item.rel, label: label, percent: 100 });
            }
        }
        this.busy = false;
        if (failed.length) {
            box.finish(false, '上传失败 ' + failed.length + ' 个');
            this.showTransferFailed('拖入上传', failed);
        } else {
            box.finish(true, '已上传 ' + okCount + ' 个文件');
        }
        await this.refresh();
    },

};
