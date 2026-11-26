// 指挥台启动兜底（从 tasks.js 拆出，工作项 F3）：反馈 aa98a26f「任务视图在移动端
// 直接全部空白了」。Vue 的 mount 是先 textContent="" 清空容器、成功返回后才摘
// v-cloak——中途任何一步抛错（Vue/mixin 全局没加载出来、渲染抛错）就留下一块
// 摘不掉 v-cloak 的永久白板，而且壳里 iframe 的报错在顶层看不到（主人手机上只
// 见到整页空白，顶层 console 一无所获）。run(boot) 把整段启动包进 try/catch：
// 失败就摘掉 v-cloak 并就地给出可见报错，白屏从「页面的终点」变成「一句话能
// 看见的故障」。
// 页面侧挂 window.WPTasksBoot（照 WPTasksResult 同一约定）；run/fail 经
// module.exports 供 node 单测（tests/js/tasks_boot.test.mjs）。
(function () {
    'use strict';

    function fail(err) {
        var host = (typeof document !== 'undefined') ? document.getElementById('app') : null;
        if (!host) { return; }
        host.removeAttribute('v-cloak');
        host.textContent = '指挥台没能启动：' + String((err && err.message) || err)
            + '。请刷新重试；反复出现请截图反馈。';
    }

    function run(boot) {
        try {
            boot();
        } catch (err) {
            fail(err);
        }
    }

    if (typeof window !== 'undefined') {
        window.WPTasksBoot = { run: run, fail: fail };
    }
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = { run: run, fail: fail };
    }
})();
