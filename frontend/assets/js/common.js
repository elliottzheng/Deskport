// 共享格式化与转义 — 全站唯一实现（页面通过 window.WPCommon 调用）
(function () {
    'use strict';

    function fmtSize(n) {
        if (n === null || n === undefined || n === '') { return '-'; }
        var v = Number(n);
        if (!isFinite(v)) { return '-'; }
        var units = ['B', 'KB', 'MB', 'GB', 'TB'];
        var i = 0;
        while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
        return v.toFixed(v >= 100 || i === 0 ? 0 : 1) + ' ' + units[i];
    }

    function fmtTime(ts) {
        if (!ts) { return '-'; }
        return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false });
    }

    // 收件箱用的相对时间
    function fmtAgo(ts) {
        if (!ts) { return ''; }
        var diff = Date.now() / 1000 - ts;
        if (diff < 60) { return '刚刚'; }
        if (diff < 3600) { return Math.floor(diff / 60) + ' 分钟前'; }
        if (diff < 86400) { return Math.floor(diff / 3600) + ' 小时前'; }
        if (diff < 172800) { return '昨天'; }
        var d = new Date(ts * 1000);
        return (d.getMonth() + 1) + '-' + d.getDate() + ' ' +
            String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
    }

    function escapeHtml(s) {
        return String(s === null || s === undefined ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    // ---- 统一确认对话框 ----
    // 取代分散各页的原生 confirm(): 原生弹窗在移动端是系统样式、按钮文案不可定制,
    // 桌面端也会被浏览器当成阻塞式对话框。返回 Promise<boolean>。
    // opts: {title, okText, cancelText, danger}
    // DOM 只创建一次并复用: 若每次打开都重建, 旧节点仍留在文档里,
    // getElementById 会拿到已orphan 的按钮, 点击无响应 (由回归测试抓出)。
    var confirmEl = null;
    var confirmResolve = null;

    function confirmClose(result) {
        if (confirmEl) { confirmEl.style.display = 'none'; }
        var resolve = confirmResolve;
        confirmResolve = null;
        if (resolve) { resolve(result); }
    }

    function confirmEnsureDom() {
        if (confirmEl) { return; }
        confirmEl = document.createElement('div');
        confirmEl.className = 'modal-mask';
        confirmEl.id = 'wp-confirm';
        confirmEl.style.display = 'none';
        confirmEl.innerHTML =
            '<div class="modal" role="dialog" aria-modal="true">' +
            '<div class="modal-title" id="wp-confirm-title"></div>' +
            '<p class="modal-meta" id="wp-confirm-msg"></p>' +
            '<div class="modal-actions">' +
            '<button class="btn btn-primary" id="wp-confirm-ok"></button>' +
            '<button class="btn btn-ghost" id="wp-confirm-cancel"></button>' +
            '</div></div>';
        document.body.appendChild(confirmEl);
        confirmEl.querySelector('#wp-confirm-ok')
            .addEventListener('click', function () { confirmClose(true); });
        confirmEl.querySelector('#wp-confirm-cancel')
            .addEventListener('click', function () { confirmClose(false); });
        // 点遮罩 = 取消 (与其它弹层一致); Esc 同样取消
        confirmEl.addEventListener('click', function (e) {
            if (e.target === confirmEl) { confirmClose(false); }
        });
        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape' && confirmResolve) { confirmClose(false); }
        });
    }

    function confirmDialog(message, opts) {
        opts = opts || {};
        confirmEnsureDom();
        confirmEl.querySelector('#wp-confirm-title').textContent = opts.title || '请确认';
        var msgEl = confirmEl.querySelector('#wp-confirm-msg');
        // textContent 写入不解析 HTML; \n 靠 pre-wrap 保留换行
        msgEl.textContent = String(message === null || message === undefined ? '' : message);
        msgEl.style.whiteSpace = 'pre-wrap';
        var ok = confirmEl.querySelector('#wp-confirm-ok');
        ok.textContent = opts.okText || '确定';
        ok.classList.toggle('btn-danger', !!opts.danger);
        confirmEl.querySelector('#wp-confirm-cancel').textContent =
            opts.cancelText || '取消';
        confirmEl.style.display = 'flex';
        // 上一个未答复的确认按取消处理, 避免悬挂 Promise
        if (confirmResolve) { confirmResolve(false); }
        return new Promise(function (resolve) { confirmResolve = resolve; });
    }

    // ---- 上传进度卡片 ----
    // fetch 不暴露上传进度, 所以需要进度条的上传走 XMLHttpRequest。
    // 卡片 DOM 只建一次复用 (与 confirm 同一个坑: 重建会让 getElementById
    // 拿到 orphan 节点)。
    var uplEl = null;
    var uplHideTimer = null;

    function uplEnsure() {
        if (uplEl) { return; }
        uplEl = document.createElement('div');
        uplEl.className = 'upl-box';
        uplEl.id = 'wp-upl';
        uplEl.innerHTML =
            '<div class="upl-title" id="wp-upl-title"></div>' +
            '<div class="upl-file" id="wp-upl-file"></div>' +
            '<div class="upl-bar"><i id="wp-upl-fill"></i></div>' +
            '<div class="upl-row">' +
            '<span id="wp-upl-left"></span><span id="wp-upl-pct"></span></div>';
        document.body.appendChild(uplEl);
    }

    function fmtPct(loaded, total) {
        if (!total) { return '0%'; }
        return Math.min(100, Math.round(loaded / total * 100)) + '%';
    }

    function uploadOpen(title) {
        uplEnsure();
        clearTimeout(uplHideTimer);
        uplEl.className = 'upl-box';
        uplEl.style.display = 'block';
        uplEl.querySelector('#wp-upl-title').textContent = title || '上传中';
        uplEl.querySelector('#wp-upl-file').textContent = '';
        uplEl.querySelector('#wp-upl-fill').style.width = '0';
        uplEl.querySelector('#wp-upl-left').textContent = '';
        uplEl.querySelector('#wp-upl-pct').textContent = '0%';
    }

    function uploadProgress(opts) {
        if (!uplEl) { return; }
        opts = opts || {};
        uplEl.classList.remove('is-ok', 'is-err');
        if (opts.file) {
            uplEl.querySelector('#wp-upl-file').textContent = opts.file;
            uplEl.querySelector('#wp-upl-file').title = opts.file;
        }
        if (opts.label) { uplEl.querySelector('#wp-upl-left').textContent = opts.label; }
        var pct = opts.percent;
        if (pct === undefined && opts.loaded !== undefined && opts.total) {
            pct = Math.round(opts.loaded / opts.total * 100);
        }
        uplEl.querySelector('#wp-upl-pct').textContent = (pct || 0) + '%';
        uplEl.querySelector('#wp-upl-fill').style.width = (pct || 0) + '%';
    }

    function uploadFinish(ok, text) {
        if (!uplEl) { return; }
        uplEl.classList.toggle('is-ok', !!ok);
        uplEl.classList.toggle('is-err', !ok);
        uplEl.querySelector('#wp-upl-title').textContent = text || (ok ? '已完成' : '失败');
        uplEl.querySelector('#wp-upl-fill').style.width = '100%';
        uplEl.querySelector('#wp-upl-pct').textContent = ok ? '100%' : '';
        clearTimeout(uplHideTimer);
        uplHideTimer = setTimeout(function () {
            uplEl.style.display = 'none';
            uplEl.classList.remove('is-ok', 'is-err');
        }, 2600);
    }

    function uploadClose() {
        if (uplEl) { uplEl.style.display = 'none'; }
        clearTimeout(uplHideTimer);
    }

    // 用 XMLHttpRequest POST 表单并回调上传进度 (fetch 不支持上传进度)
    function postProgress(url, formData, onProgress, timeoutMs) {
        return new Promise(function (resolve, reject) {
            var xhr = new XMLHttpRequest();
            xhr.open('POST', url);
            xhr.timeout = timeoutMs || 0;
            xhr.upload.onprogress = function (e) {
                if (e.lengthComputable && onProgress) {
                    onProgress(e.loaded, e.total);
                }
            };
            xhr.onload = function () {
                var data = {};
                try { data = JSON.parse(xhr.responseText); } catch (err) { /* 非 JSON */ }
                if (xhr.status >= 200 && xhr.status < 300) { resolve(data); }
                else { reject(new Error(data.error || ('HTTP ' + xhr.status))); }
            };
            xhr.onerror = function () { reject(new Error('网络错误')); };
            xhr.ontimeout = function () { reject(new Error('请求超时')); };
            xhr.send(formData);
        });
    }

    // ---- 全屏: 让 iframe 里的弹窗占满真窗口 ----
    // iframe 需带 allow="fullscreen" (shell.js 创建时已加), 否则浏览器拒绝
    function fullscreenToggle(el) {
        var doc = document;
        var target = el || doc.documentElement;
        if (doc.fullscreenElement) { return doc.exitFullscreen(); }
        var req = target.requestFullscreen || target.webkitRequestFullscreen;
        if (!req) { return Promise.reject(new Error('浏览器不支持全屏')); }
        return req.call(target).catch(function (e) {
            var m = '无法进入全屏: ' + (e && e.message || e);
            try { if (window.WPCommon && WPCommon.toast) { /* 页面未接 toast 时静默 */ } } catch (err) {}
            throw new Error(m);
        });
    }

    // 远端 cwd 占位符（批次 NODE-OS）：跟着所选执行点自报的平台变——
    // windows → C:\work，linux/darwin → /home/me/project，未知 → /path；
    // 执行点给了 defaultCwd（它自己的建议目录）时优先用真的
    function cwdExample(node) {
        if (node && node.defaultCwd) { return node.defaultCwd; }
        var os = (node && node.os) || '';
        if (os === 'windows') { return 'C:\\work'; }
        if (os === 'linux' || os === 'darwin') { return '/home/me/project'; }
        return '/path';
    }

    function taskCwd(node, value) {
        var text = String(value || '').trim();
        if (text) { return text; }
        return node && node.defaultCwd ? String(node.defaultCwd) : '';
    }

    function taskCwdHint(node, value) {
        if (String(value || '').trim()) { return ''; }
        var fallback = taskCwd(node, '');
        return fallback ? '留空将使用执行点缺省目录：' + fallback
            : '该执行点未上报缺省目录，请填写远端工作目录。';
    }

    // ---- 就地错误条（批次 U 返工）：行动失败在出错的那一行显示，几秒后自愈 ----
    // 错误袋是 Vue 实例 data 里的一个对象（field 名），按 key 存文案；同 key
    // 重复出现只留最新一条，ttl 到了自动消失（下次成功由调用方 clearError）。
    // 定时器句柄放模块级——不进响应式数据，免得被 Vue 代理。
    var _flashTimers = {};

    function flashError(vm, field, key, msg, ttlMs) {
        var bag = Object.assign({}, vm[field]);
        bag[key] = String(msg || '出错了，请稍后再试');
        vm[field] = bag;
        var tk = field + '|' + key;
        if (_flashTimers[tk]) { clearTimeout(_flashTimers[tk]); }
        _flashTimers[tk] = setTimeout(function () {
            var next = Object.assign({}, vm[field]);
            delete next[key];
            vm[field] = next;
        }, ttlMs || 5000);
    }

    function clearError(vm, field, key) {
        var bag = vm[field] || {};
        if (!bag[key]) { return; }
        var next = Object.assign({}, bag);
        delete next[key];
        vm[field] = next;
    }

    window.WPCommon = {
        fmtSize: fmtSize,
        fmtTime: fmtTime,
        fmtAgo: fmtAgo,
        escapeHtml: escapeHtml,
        confirm: confirmDialog,
        flashError: flashError,
        clearError: clearError,
        fullscreenToggle: fullscreenToggle,
        cwdExample: cwdExample,
        taskCwd: taskCwd,
        taskCwdHint: taskCwdHint,
        uploadBox: {
            open: uploadOpen,
            progress: uploadProgress,
            finish: uploadFinish,
            close: uploadClose,
        },
        postProgress: postProgress,
    };

    // ---- 统一 tooltip：把分散的原生 title 升级成可读的悬浮说明 ----
    (function () {
        if (!window.matchMedia || !window.matchMedia('(hover: hover)').matches) {
            return;
        }
        var box = null;
        var timer = null;
        var active = null;

        function ensureBox() {
            if (!box) {
                box = document.createElement('div');
                box.className = 'ui-tooltip';
                box.setAttribute('role', 'tooltip');
                box.hidden = true;
                document.body.appendChild(box);
            }
            return box;
        }

        function restore() {
            if (active && active.getAttribute('data-tip-title')) {
                active.setAttribute('title', active.getAttribute('data-tip-title'));
                active.removeAttribute('data-tip-title');
            }
        }

        function hide() {
            clearTimeout(timer);
            timer = null;
            if (box) { box.hidden = true; }
            restore();
            active = null;
        }

        function place(el) {
            var r = el.getBoundingClientRect();
            var b = ensureBox();
            b.textContent = el.getAttribute('data-tip-title') || '';
            b.hidden = false;
            var bw = b.offsetWidth;
            var bh = b.offsetHeight;
            var left = r.left + r.width / 2 - bw / 2;
            left = Math.max(8, Math.min(left, window.innerWidth - bw - 8));
            var top = r.top - bh - 8;
            if (top < 8) { top = r.bottom + 8; }
            b.style.left = left + 'px';
            b.style.top = top + 'px';
        }

        function show(el) {
            var text = el.getAttribute('title');
            if (!text) { return; }
            el.setAttribute('data-tip-title', text);
            el.removeAttribute('title');
            active = el;
            place(el);
        }

        function targetOf(e) {
            var el = e.target.closest('[title]');
            if (!el || el.tagName === 'IFRAME') { return null; }
            return el;
        }

        document.addEventListener('mouseover', function (e) {
            var el = targetOf(e);
            if (!el || el === active || (active && active.contains(el))) { return; }
            hide();
            timer = setTimeout(function () { show(el); }, 350);
        });
        document.addEventListener('mouseout', function (e) {
            if (!active) { return; }
            if (e.relatedTarget && active.contains(e.relatedTarget)) { return; }
            hide();
        });
        document.addEventListener('focusin', function (e) {
            var el = targetOf(e);
            if (!el) { return; }
            hide();
            show(el);
        });
        document.addEventListener('focusout', hide);
        document.addEventListener('scroll', hide, true);
        document.addEventListener('mousedown', hide, true);
        window.addEventListener('resize', hide);
    })();
})();