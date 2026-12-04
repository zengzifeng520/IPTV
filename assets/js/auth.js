/* 站点公共脚本：免费访问状态 + 实时北京时间时钟
   ------------------------------------------------------------
   原 auth.js 中的赞助码、订阅 token、套餐与付款逻辑已全部移除，
   只保留页面脚本需要的 IVAUTH.user() 兼容接口与页脚时钟。 */
(function () {
  "use strict";

  window.IVAUTH = {
    user: function () {
      return {
        sid: "",
        sidText: "",
        phone: "",
        phoneMask: "公开访问",
        region: "",
        member: false,
        expired: false,
        exp: 0,
        expText: "",
        lastExp: 0,
        lastExpText: "",
        lastPlanName: "",
        order: "",
        plan: "",
        planName: "",
        price: 0,
        daysLeft: 0,
      };
    },
    isMember: function () {
      return false;
    },
  };
})();

/* ============================================================
   实时北京时间时钟（页脚「数据更新」下方的跳动时钟）
   所有页面都加载 auth.js，这里统一初始化 #liveClock
   ============================================================ */
(function () {
  // 站点上线日（北京时间 2026-10-25），「已运行 N 天」从这天开始算
  var SITE_START = Date.UTC(2026, 9, 25);

  function pad(n) {
    return n < 10 ? "0" + n : "" + n;
  }

  // 北京时间 = UTC_now + 8 小时，再用 UTC 取值，跟本机时区无关
  function bjNow() {
    return new Date(Date.now() + 8 * 3600 * 1000);
  }

  function tick() {
    var el = document.getElementById("liveClock");
    var run = document.getElementById("runDays");
    var now = bjNow();
    if (el) {
      el.textContent =
        "北京时间 " +
        now.getUTCFullYear() + "-" + pad(now.getUTCMonth() + 1) + "-" + pad(now.getUTCDate()) +
        " " + pad(now.getUTCHours()) + ":" + pad(now.getUTCMinutes()) + ":" + pad(now.getUTCSeconds());
    }
    if (run) {
      var today = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate());
      var days = Math.floor((today - SITE_START) / 86400000) + 1;
      if (days < 1) days = 1;
      run.textContent = "本站已运行 " + days + " 天";
    }
  }
  tick();
  setInterval(tick, 1000);
})();
