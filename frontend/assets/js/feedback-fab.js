// FAB 落位与避让（从 feedback-panel.js 拆出，批次 FB-5）：反馈悬浮按钮放哪、什么时候让位。
// 四件事：
//   1. M4 存量：页面出现底部工具条（文件多选、收件箱操作栏、终端虚拟键、控制台 FAB）时
//      抬高 72px；全屏浮层打开时收起；
//   2. FB-5 桌面避让：探测 FAB 是否压住可交互元素（设置页目录行、表单提交钮等，
//      含壳里 iframe 内的元素），压住就上移两档，躲不开就藏起；
//   3. FB-5 滚动让位：桌面滚动时 FAB 隐藏（滚停复现并重新探测）；壳里页面装在
//      iframe，滚动发生在 iframe 文档内，给每个同源 iframe 的 window 也挂一份；
//   4. 观察者重排（批次 fab-avoid）：底部障碍的出现/消失大多是属性突变，不产生
//      scroll/resize/click——终端滚上来时 #scroll-bottom 的 hidden 就是 xterm
//      内部滚动，window 毫无事件，FAB 于是压在「回到底部」上（主人 11-13/11-17
//      三次投诉）。MutationObserver 盯 body 与各障碍元素的 class/hidden，
//      变化经防抖跑 place()；自己写出去的 fb-* class 不触发（否则自激振荡）。
//      移动端抬升距离按障碍实测算（控制键条换行叠高 + 回底钮，固定 72px 让不开）；
//      桌面维持 72px + 命中探针。
//   5. 批次 fab-corridor：桌面也走实测（同一 raisePxFromRects），#terminal 底边
//      常备「回底钮走廊」——↓ 钮随 xterm 滚动现身/隐藏，把它当动态障碍躲就是
//      「点了反馈按钮跳来跳去」的根源；走廊常备后静息位永远在 ↓ 之上，↓ 开合
//      不再改变几何。探针补右下角点位（↓ 悬在 FAB 右下区域，三点探针漏判），
//      fb-lift1/2 改为叠加 --fb-raise（否则量出来的抬升会被档位整体替换）。
// 移动端（≤640px）维持 M4 口径，不参与避让与滚动隐藏。
// 页面侧挂到 window.WPFeedbackPanel.fab（沿用既有入口，不为 FAB 新增 window 全局，
// 与 tasks-tree.js 挂 WPTasksOverview.tree 同一约定）。
(function () {
    'use strict';

    var scrollTimer = null;
    var mutateTimer = null;
    var observers = [];

    // 本模块自己写上去的 body class：观察者见到这些变化不重排（防自激）
    var FB_SELF_CLASSES = ['fb-open', 'fb-raise', 'fb-scroll',
                           'fb-lift1', 'fb-lift2', 'fb-avoid', 'fb-hide'];
    // 抬升判据（可见的底部障碍）
    var RAISE_SEL = '.bottombar:not([hidden]), .inbox-actionbar:not([hidden]),'
        + ' #control-keys:not(.hidden), .ctl-fab';
    // 观察过滤器用基础名（不带 :not）：元素「变隐藏」时反而不匹配可见性选择器，
    // 收起事件会被漏掉——出现与消失都要重排
    var WATCH_SEL = '.bottombar, .inbox-actionbar, #control-keys, .ctl-fab,'
        + ' .more-sheet, #sftp-panel';
    // 值得为之重排的突变目标：body 自己、底部障碍元素、可交互元素（出现/消失）
    var INTERACTIVE_SEL = 'button, a, [role="button"], input, select, textarea, summary';

    // 回底钮走廊高度：↓ 悬浮在容器右下（bottom 16 + 钮高 38，粗屏 42 取大），
    // 走廊只折算钮区本身；与障碍的 16px 间距由 raisePxFromRects 统一加——
    // #terminal 底边往上 54px + 16px 间距里不许有 FAB
    var TERM_CORRIDOR = 54;

    function isMobileWidth() {
        return !!(window.matchMedia && window.matchMedia('(max-width: 640px)').matches);
    }

    // class 变化是否只发生在本模块自管的 fb-* 上（纯函数，node 单测直接打）
    function classDeltaIsSelf(oldValue, className) {
        var before = String(oldValue || '').split(/\s+/);
        var after = String(className || '').split(/\s+/);
        var diff = before.filter(function (c) { return c && after.indexOf(c) < 0; })
            .concat(after.filter(function (c) { return c && before.indexOf(c) < 0; }));
        return diff.every(function (c) { return FB_SELF_CLASSES.indexOf(c) >= 0; });
    }

    function mutationMatters(mutation, doc) {
        var t = mutation.target;
        if (!t || t.nodeType !== 1) { return false; }
        var body = (doc || document).body;
        if (t === body) {
            if (mutation.attributeName === 'class') {
                return !classDeltaIsSelf(mutation.oldValue, body.className);
            }
            return true;
        }
        if (t.matches && (t.matches(WATCH_SEL) || t.matches(INTERACTIVE_SEL))) {
            return true;
        }
        return false;
    }

    // 底部障碍的真实矩形（同文档 + 同源 iframe 合成）：控制键条会随屏宽换行叠高，
    // 终端回底钮（xterm 内部滚动现身，无 window 事件）也会落在 FAB 头上——
    // 固定 72px 档位量不出这些，抬升距离按实测算。
    // #terminal（终端/SSH 共用容器 id）按「回底钮走廊」计：↓ 钮悬浮在容器右下
    // （bottom 16 + 高 38，粗屏 42），它随 xterm 滚动随时现身/隐藏——把它当
    // 动态障碍躲（探测到才抬）就是主人 11-17「按钮跳来跳去」的根源：每滚一次
    // 抬一次落一次。改成常备走廊：#terminal 底边往上留出一颗钮的高度，FAB 的
    // 静息位永远在 ↓ 之上，↓ 现身与否都不再改变几何（place 幂等 → 不动）。
    function obstacleRects() {
        var rects = [];
        var sel = RAISE_SEL + ', #scroll-bottom:not([hidden]), .term-fab:not([hidden]), #terminal';
        var nodes = document.querySelectorAll(sel);
        for (var i = 0; i < nodes.length; i++) {
            var r = nodes[i].getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) { continue; }
            if (nodes[i].id === 'terminal') {
                rects.push({ top: r.bottom - TERM_CORRIDOR, terminal: true });
            } else {
                rects.push(r);
            }
        }
        var frames = document.querySelectorAll('iframe');
        for (var f = 0; f < frames.length; f++) {
            var doc = null;
            try { doc = frames[f].contentDocument; } catch (e) { continue; }
            if (!doc) { continue; }
            var fr = frames[f].getBoundingClientRect();
            var inner = doc.querySelectorAll(sel);
            for (var j = 0; j < inner.length; j++) {
                var ir = inner[j].getBoundingClientRect();
                if (ir.width <= 0 || ir.height <= 0) { continue; }
                if (inner[j].id === 'terminal') {
                    rects.push({ top: fr.top + ir.bottom - TERM_CORRIDOR, terminal: true });
                } else {
                    rects.push({ top: fr.top + ir.top });
                }
            }
        }
        return rects;
    }

    // 移动端实测抬升：把 FAB 底边抬到「最高障碍顶边 - 16px」处。桌面维持固定
    // 72px + 命中探针（探针在移动端会误伤文件页列表行，M4 口径不开）。
    // 幂等：几何没变就不写 class/变量——重复 place()（点击、观察者抖动）不再
    // 把 bottom 过渡一次次重启，FAB 不会"跳来跳去"
    var baseBottom = null;      // 不含 raise 的底偏移缓存（测量时掐过渡读）
    var appliedRaise = -1;      // 当前已应用的抬升像素；-1 = 未初始化
    var wasMobile = null;

    function readBase(fab) {
        // 只准在 place() 的禁过渡窗口内调用：移除 fb-raise 后必须瞬时拿到基础偏移，
        // 有过渡时读到的是动画中间值
        if (baseBottom == null || !document.body.classList.contains('fb-raise')) {
            document.body.classList.remove('fb-raise');
            baseBottom = parseFloat(getComputedStyle(fab).bottom) || 0;
        }
        return baseBottom;
    }

    // 抬升几何（纯函数，node 单测直接打）：rects 是 obstacleRects 的产物（同文档
    // 元素带完整矩形、iframe/走廊只带 top），need = 让 FAB 底边落到「最高障碍顶边
    // - 16px」处；不够抬（低于基础偏移）就回 0。桌面与移动共用同一套——桌面原来
    // 是固定 72px + 命中探针，量不出控制键条换行叠高与回底钮走廊，压住 ↓ 的
    // 三次投诉都出自这里（767e89b1/e91d7994/4bc8024f）
    function raisePxFromRects(rects, vh, baseBottom) {
        var need = 0;
        for (var i = 0; i < rects.length; i++) {
            var gap = (vh - rects[i].top) + 16;
            if (gap > need) { need = gap; }
        }
        return need > baseBottom ? Math.round(need - baseBottom) : 0;
    }

    // 移动端目标抬升量：只算不写（写入延后到过渡恢复之后，见 place）。
    // 必须在 place() 的禁过渡窗口内调用——readBase 要瞬时拿到不含 raise 的基础偏移
    function computeMeasuredRaise(fab) {
        var base = readBase(fab);
        var vh = window.innerHeight || 0;
        return raisePxFromRects(obstacleRects(), vh, base);
    }

    function applyRaise(want) {
        if (want === appliedRaise) { return; }     // 幂等：几何没变不写不动画
        appliedRaise = want;
        if (want > 0) {
            document.body.style.setProperty('--fb-raise', want + 'px');
            document.body.classList.add('fb-raise');
        } else {
            document.body.style.removeProperty('--fb-raise');
            document.body.classList.remove('fb-raise');
        }
    }

    function place() {
        // 跨移动/桌面边界（旋转、缩放）时基础偏移与媒体查询都可能变：缓存作废重算
        var mobile = isMobileWidth();
        if (mobile !== wasMobile) {
            wasMobile = mobile;
            baseBottom = null;
            appliedRaise = -1;
        }
        var fab = document.querySelector('.fb-fab');
        // 测量与探测全程禁过渡：bottom 的 .18s 动画会让 getComputedStyle/
        // getBoundingClientRect 返回中间值——基础偏移读歪（实测 171 vs 真实 104）、
        // 桌面探针连判三档全"压住"误藏 FAB。最终态在恢复过渡后才写，动画留给它
        if (fab) { fab.style.transition = 'none'; }
        // 控制键条的容器是 #control-keys（旧选择器 .term-vkeys 根本不存在，等于没抬过——
        // 手机反馈「反馈按钮挡住了到底部的按钮」就是它压在控制键条上）
        var raise = document.querySelector('.bottombar:not([hidden]), .inbox-actionbar:not([hidden]), #control-keys:not(.hidden), .ctl-fab');
        // 壳（/app）里终端与 SSH 是 iframe：控制键条在 iframe 里面，外层选择器看不见它，
        // 但浮按钮画在壳文档上、永远盖在 iframe 之上，所以按"当前视图"判断
        var frame = document.querySelector('iframe');
        var src = frame ? (frame.getAttribute('src') || '') : '';
        if (/\/terminal|\/ssh/.test(src)) { raise = raise || document.body; }
        // 全屏浮层（移动端 SFTP 面板铺满整屏）打开时直接收起：那时抬起来也会压在
        // 浮层底部的操作行（新建/上传/删除）上，用户报过"挡住到底部的按钮"
        var sftp = document.getElementById('sftp-panel');
        var covered = !!(sftp && sftp.offsetParent !== null && getComputedStyle(sftp).display !== 'none')
            || !!document.querySelector('.more-sheet:not([hidden])');
        document.body.classList.toggle('fb-hide', covered);
        var want = -1;
        if (mobile) {
            want = fab ? computeMeasuredRaise(fab) : 0;   // 实测：控制键条换行叠高/回底钮现身都按真实矩形算
        } else {
            // 桌面同样实测（回底钮走廊、控制键条换行叠高都量得出——固定 72px 档
            // 量不出这些，主人 11-13/11-17「挡住到底部的按钮」三连就是这么漏的），
            // 但保住 72px 底档：底部工具条/终端壳视图在时 FAB 至少抬一档。
            // 在禁过渡窗口内就写：探针必须量到抬升后的终态几何，量中间动画值
            // 会连判三档全"压住"误藏 FAB（fab-avoid 批实测）。桌面抬降变少动画
            // （改为落位即所得），换来探针判定准确与"不再跳来跳去"
            var floor = raise ? 72 : 0;
            var measured = fab ? raisePxFromRects(obstacleRects(), window.innerHeight || 0, readBase(fab)) : 0;
            applyRaise(Math.max(floor, measured));
        }
        // FB-5 桌面避让：FAB 压在可交互元素（设置页目录行、表单提交钮等）上时就地
        // 上移两档，还躲不开就藏起；滚动中另有 fb-scroll 整体隐藏（见 onScroll）
        var lift = 0;
        if (!mobile && !covered) {
            for (var k = 0; k <= 2; k++) {
                document.body.classList.toggle('fb-lift1', k === 1);
                document.body.classList.toggle('fb-lift2', k === 2);
                if (!fabBlocked()) { lift = k; break; }
                lift = -1;
            }
        }
        document.body.classList.toggle('fb-lift1', lift === 1);
        document.body.classList.toggle('fb-lift2', lift === 2);
        document.body.classList.toggle('fb-avoid', lift < 0);
        if (fab) {
            void fab.offsetWidth;             // 强制回流：禁过渡下的判定立即生效
            fab.style.transition = '';
        }
        if (mobile && want >= 0) { applyRaise(want); }   // 恢复过渡后才写：抬升走动画
    }

    function fabBlocked() {
        var fab = document.querySelector('.fb-fab');
        if (!fab) { return false; }
        // 注意不能用 offsetParent 判可见：fixed 元素的 offsetParent 恒为 null
        var cs = getComputedStyle(fab);
        if (cs.display === 'none' || cs.visibility === 'hidden') { return false; }
        var r = fab.getBoundingClientRect();
        if (r.width < 1 || r.bottom < 0 || r.top > (window.innerHeight || 0)) { return false; }
        // 四角探针：右下角必须有——终端/SSH 的回底钮（↓）就悬在 FAB 的右下
        // 区域（term-fab right 14-20 / bottom 14-16），只探中上左会漏判，
        // 表现为"有时候还是会挡住下到底部的按钮"（e91d7994）
        var pts = [[r.left + r.width / 2, r.top + r.height / 2], [r.right - 10, r.top + 10],
                   [r.left + 10, r.bottom - 10], [r.right - 10, r.bottom - 10]];
        for (var i = 0; i < pts.length; i++) { if (interactiveAt(pts[i][0], pts[i][1])) { return true; } }
        return false;
    }

    // 该点上最顶层的非反馈元素是否可交互；命中 iframe 时钻进去看（壳里页面装在 iframe
    // 里，外层只摸得到 iframe 元素本身，不钻进去等于没避开）
    function interactiveAt(x, y) {
        var stack = document.elementsFromPoint ? document.elementsFromPoint(x, y) : [];
        for (var i = 0; i < stack.length; i++) {
            var node = stack[i];
            if (!node || node.nodeType !== 1) { continue; }
            if (node.closest && node.closest('.fb-root')) { continue; }
            if (node.tagName === 'IFRAME') {
                var doc = null;
                try { doc = node.contentDocument; } catch (e) { /* 跨源 */ }
                if (doc && doc.body) {
                    var r = node.getBoundingClientRect();
                    var hit = doc.elementFromPoint(x - r.left, y - r.top);
                    if (hit) { return isInteractive(hit); }
                }
                continue;   // 读不到：看它下面一层
            }
            return isInteractive(node);
        }
        return false;
    }

    function isInteractive(node) {
        if (!node || node.nodeType !== 1) { return false; }
        var tag = node.tagName.toLowerCase();
        if (/^(button|a|input|select|textarea|summary|label|option)$/.test(tag)) { return true; }
        var role = node.getAttribute && node.getAttribute('role');
        if (role && /^(button|link|checkbox|switch|tab)$/.test(role)) { return true; }
        if (node.isContentEditable) { return true; }
        var view = node.ownerDocument && node.ownerDocument.defaultView;
        // Vue 的 @click 行/卡片不带语义标签，鼠标样式（pointer）就是判定
        return !!(view && view.getComputedStyle(node).cursor === 'pointer');
    }

    // FB-5：桌面滚动时 FAB 让位（滚停复现并重新探测避让）；移动端 M4 口径不参与
    function onScroll() {
        if (isMobileWidth()) { return; }
        document.body.classList.add('fb-scroll');
        if (scrollTimer) { clearTimeout(scrollTimer); }
        scrollTimer = setTimeout(function () {
            scrollTimer = null;
            document.body.classList.remove('fb-scroll');
            place();
        }, 180);
    }

    function hookFrame(frame) {
        if (!frame) { return; }
        var doc = null;
        try { doc = frame.contentDocument; } catch (e) { return; }
        var win = doc ? doc.defaultView : null;
        if (!doc || !win) { return; }
        // 记 Document 而不是布尔或 window：iframe 导航必然换 Document，但浏览器不
        // 一定换 Window 对象（实测同内核下 reload 复用 Window、只换 Document 并清掉
        // Window 上的监听器）——按 window 判重会把补挂漏掉，滚动让位从此失效
        if (frame.__wpFbDoc === doc) { return; }
        frame.__wpFbDoc = doc;
        win.addEventListener('scroll', onScroll, { passive: true });
        observeDoc(doc);
    }

    // 观察一个文档里的属性突变（body 自身 + 障碍/可交互元素的 class 与 hidden）：
    // 底部 UI 的开合大多只改属性，不产生 scroll/resize/click，不观察就不知道
    function observeDoc(doc) {
        if (!doc || !doc.body || typeof MutationObserver === 'undefined') { return; }
        if (doc.__wpFbObserved) { return; }
        doc.__wpFbObserved = true;
        var obs = new MutationObserver(function (records) {
            var matters = false;
            for (var i = 0; i < records.length; i++) {
                if (mutationMatters(records[i], doc)) { matters = true; break; }
            }
            if (!matters) { return; }
            if (mutateTimer) { clearTimeout(mutateTimer); }
            mutateTimer = setTimeout(function () {
                mutateTimer = null;
                place();
            }, 120);
        });
        obs.observe(doc.body, {
            attributes: true,
            attributeFilter: ['class', 'hidden'],
            subtree: true,
            childList: true                      // 直接挂在 body 下的新底部条
        });
        observers.push(obs);
    }

    function hookFrames() {
        var frames = document.querySelectorAll('iframe');
        for (var i = 0; i < frames.length; i++) { hookFrame(frames[i]); }
    }

    // 壳的 iframe 按需创建：给容器挂 capture 的 load（iframe 的 load 不冒泡但能被
    // 祖先捕获），任意框就绪后补挂 scroll + 重排避让
    function watch() {
        hookFrames();
        observeDoc(document);
        var host = document.getElementById('shell-frames');
        if (host) {
            host.addEventListener('load', function () {
                hookFrames();
                setTimeout(place, 250);
            }, true);
        }
    }

    var api = {
        place: place,
        onScroll: onScroll,
        watch: watch,
        classDeltaIsSelf: classDeltaIsSelf,
        mutationMatters: mutationMatters,
        raisePxFromRects: raisePxFromRects
    };
    if (typeof window !== 'undefined' && window.WPFeedbackPanel) {
        window.WPFeedbackPanel.fab = api;
    }
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
})();
