// 设置页「登录设备」扫码配对：生成一次性配对二维码，手机扫码即登录（不用输密码）。
(function () {
    'use strict';
    function mixin() {
        return {
            data: function () { return { pairPayload: '', pairCountdown: 0 }; },
            methods: {
    async makePairCode() {
        if (this.deviceBusy) { return; }
        this.deviceError = '';
        this.deviceBusy = true;
        try {
            const r = await fetch('/api/settings/devices/pair-code', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: '{}',
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) { throw new Error(data.error || ('HTTP ' + r.status)); }
            this.pairPayload = data.payload || '';
            this.pairCountdown = data.expiresIn || 300;
            await this.$nextTick();
            const box = this.$refs.pairQr;
            if (box) {
                box.innerHTML = '';
                // eslint-disable-next-line no-undef
                new QRCode(box, { text: this.pairPayload, width: 220, height: 220,
                                  correctLevel: QRCode.CorrectLevel.M });
            }
            clearInterval(this._pairTimer);
            this._pairTimer = setInterval(() => {
                this.pairCountdown -= 1;
                if (this.pairCountdown <= 0) {
                    clearInterval(this._pairTimer);
                    this.pairPayload = '';
                }
            }, 1000);
        } catch (err) {
            this.deviceError = err.message;
        } finally {
            this.deviceBusy = false;
        }
    },
            },
        };
    }
    var api = { mixin: mixin };
    if (typeof module !== 'undefined' && module.exports) { module.exports = api; }
    if (typeof window !== 'undefined') { window.WPSettingsPair = api; }
})();
