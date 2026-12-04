/* 首页：账号状态 + 地区卡片 */
(function () {
  "use strict";

  var state = {
    proxy: null,
    regions: [],
    subs: null,
    user: null,
  };

  var el = {
    cta: document.getElementById("acctCtaInner"),
    stats: document.getElementById("stats"),
    heroNums: document.getElementById("heroNums"),
    grid: document.getElementById("regionGrid"),
    headStats: document.getElementById("headStats"),
    hsRegions: document.getElementById("hsRegions"),
    hsGateways: document.getElementById("hsGateways"),
    hsChannels: document.getElementById("hsChannels"),
    navAcct: document.getElementById("navAcct"),
    updAt: document.getElementById("updAt"),
    playWelcome: document.getElementById("playWelcome"),
    playIco: document.getElementById("playIco"),
    playTxt: document.getElementById("playTxt"),
    vinylDisc: document.getElementById("vinylDisc"),
    toast: document.getElementById("toast"),
  };

  /* ---------------------------------------------------------- 工具 */

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  var toastTimer = 0;
  function toast(msg) {
    el.toast.textContent = msg;
    el.toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.toast.classList.remove("show");
    }, 2400);
  }

  /* ---------------------------------------------------------- 欢迎语音（Web Speech TTS） */
  var WELCOME_TEXT =
    "欢迎使用本站 IPTV 直播源。本站自动采集全国各省市的组播直播源，" +
    "过滤低分辨率、保留高清，每小时自动巡检更新。祝您观看愉快。";  // _NOPAYFREE

  function initWelcomeVoice() {
    if (!el.playWelcome) return;
    var speaking = false;

    function setState(playing) {
      speaking = playing;
      if (el.vinylDisc) el.vinylDisc.classList.toggle("is-playing", playing);
      el.playIco.textContent = playing ? "■" : "▶";
      el.playTxt.textContent = playing ? "正在播放欢迎语…" : "点击黑胶播放欢迎语";
    }

    el.playWelcome.addEventListener("click", function () {
      if (!("speechSynthesis" in window)) {
        toast("当前浏览器不支持语音播放");
        return;
      }
      if (speaking) {
        speechSynthesis.cancel();
        setState(false);
        return;
      }
      var u = new SpeechSynthesisUtterance(WELCOME_TEXT);
      u.lang = "zh-CN";
      u.rate = 0.95;
      u.onstart = function () { setState(true); };
      u.onend = function () { setState(false); };
      u.onerror = function () { setState(false); };
      speechSynthesis.cancel();
      speechSynthesis.speak(u);
    });
  }

  function regionName(key) {
    for (var i = 0; i < state.regions.length; i++) {
      if (state.regions[i].key === key) return state.regions[i].name;
    }
    return key || "—";
  }

  var THUMB =
    '<svg class="ico-thumb" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">' +
    '<path d="M12 3.4a4.4 4.4 0 1 1 0 8.8 4.4 4.4 0 0 1 0-8.8Z"/>' +
    '<path d="M12 13.6c-4.1 0-7.4 2.2-7.4 4.9v1.7h14.8v-1.7c0-2.7-3.3-4.9-7.4-4.9Z"/>' +
    "</svg>";

  /* ---------------------------------------------------------- 会员状态条 */

  function renderAccount() {
    var u = state.user;
    if (!u) return;

    el.navAcct.innerHTML = THUMB + "<span>会员中心</span>";
    el.navAcct.href = "account.html";

    el.cta.innerHTML =
      '<div class="cta-row">' +
      '<div class="cta-text">' +
      "<h2>" + THUMB + "开通会员</h2>" +
      "<p>频道与 M3U 订阅在线查看，付费订阅稳定省心。" +  // _NOPAYFREE
      "选择套餐 → 付款 → 自动开通，订阅链接立刻可用。</p>" +
      "</div>" +
      '<div class="cta-acts">' +
      '<a class="btn btn-primary btn-lg" href="account.html">' + THUMB + "立即开通会员</a>" +  // _RMCHAN 频道页入口已移除
      "</div>" +
      "</div>";
  }

  /* ---------------------------------------------------------- 首页订阅地址 */

  function baseUrl() {
    return location.origin + location.pathname.replace(/[^/]*$/, "");
  }

  function copyText(text, okMsg) {
    var done = function () {
      toast(okMsg || "已复制");
    };
    var fallback = function () {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy");
        done();
      } catch (err) {
        toast("复制失败，请长按选择");
      }
      document.body.removeChild(ta);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(fallback);
    } else {
      fallback();
    }
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-copy-url]");
    if (!btn) return;
    copyText(btn.dataset.copyUrl, "订阅地址已复制");
  });

  /* ---------------------------------------------------------- 统计 */

  // 数字滚动：0 → 目标值，减少动效偏好下直接落值
  function countUp(node, target, dur) {
    if (!node) return;
    var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduce || !target) { node.textContent = String(target || 0); return; }
    var t0 = performance.now();
    var d = dur || 760;
    function step(now) {
      var p = Math.min(1, (now - t0) / d);
      var e = 1 - Math.pow(1 - p, 3);
      node.textContent = String(Math.round(target * e));
      if (p < 1) requestAnimationFrame(step);
      else node.textContent = String(target);
    }
    requestAnimationFrame(step);
  }

  function renderStats() {
    var s = (state.proxy && state.proxy.stats) || {};
    /* _NOSTATS 首页不展示统计格子，只保留标题里的数字 */
    if (el.stats) el.stats.innerHTML = "";

    var nRegion = state.regions.length || 0;
    var nChannel = state.regions.reduce(function (a, r) { return a + (r.channels || 0); }, 0);
    // 网关 = 各地区中转网关去重合计（同一 IP:端口 在多个地区只算一台）
    var seen = {};
    var nHost = 0;
    state.regions.forEach(function (r) {
      (r.hosts || []).forEach(function (h) {
        var k = String(h).toLowerCase();
        if (!seen[k]) { seen[k] = 1; nHost++; }
      });
    });

    // 首页标题里的数字跟着池子走，新增地区/频道不用再改文案
    if (el.heroNums) {
      el.heroNums.textContent = nRegion + " 个地区、" + nChannel + " 个频道在架";   /* _WIN6H 按地区卡片实际可发数合计，和下方卡片对得上账 */
    }

    // 地区分类标题右侧：多少地区 / 多少台网关 / 多少频道
    countUp(el.hsRegions, nRegion);
    countUp(el.hsGateways, nHost);
    countUp(el.hsChannels, nChannel);
  }

  /* ---------------------------------------------------------- 地区卡片 */

  // 频道地址与订阅全部免费浏览
  function regionCard(r) {
    return (
      '<a class="region-card" href="#" data-r="' +
      esc(r.key) +
      '">' +
      '<div class="rc-head"><span class="rc-name">' +
      esc(r.name) +
      "</span>" +
      (r.isp ? '<span class="rc-isp">' + esc(r.isp) + "</span>" : "") +
      "</div>" +
      '<div class="rc-nums"><b>' +
      r.channels +
      "</b> 频道<span class=\"rc-dot\">·</span><b>" +
      r.streams +
      "</b> 条地址</div>" +
      '<div class="rc-foot"><span>' +
      (r.hosts || []).length +
      " 台服务器</span>" +
      '<span class="rc-go">查看频道 →</span></div>' +
      "</a>"
    );
  }

  function renderRegions() {
    if (!state.regions.length) {
      el.grid.innerHTML =
        '<div class="empty" style="grid-column:1/-1"><h3>暂无地区数据</h3><p>数据正在更新，稍后再试</p></div>';
      return;
    }
    var hs = (state.pub && state.pub.stats) || {};
    el.grid.innerHTML = state.regions.map(regionCard).join("");   /* _NOCARDS 港澳台 / 国外频道 / 酒店源卡片已下线 */
    // 标题统计由 renderStats() 负责，这里只渲染卡片
  }

  /* ---------------------------------------------------------- 交互 */

  el.grid.addEventListener("click", function (e) {
    var card = e.target.closest("[data-r]");
    if (!card) return;
    e.preventDefault();
    location.href = "region.html?r=" + encodeURIComponent(card.dataset.r);
  });

  /* ---------------------------------------------------------- 启动 */

  function boot() {
    state.user = window.IVAUTH.user();
    renderAccount();

    // 公开数据里只有频道名与条数，没有任何播放地址
    var jobs = [
      fetch("data/public/channels.json", { cache: "no-cache" }).then(function (r) {
        if (!r.ok) throw new Error("channels.json HTTP " + r.status);
        return r.json();
      }),
    ];

    Promise.all(jobs)
      .then(function (res) {
        state.pub = res[0];
        state.proxy = { stats: res[0].stats || {}, generated_at: res[0].generated_at };
        state.regions = (res[0].regions || []).slice().sort(function (a, b) {
          // _OTHERLAST 「其他」聚合组固定排最后
          var ao = String(a.key || "").toUpperCase() === "OTHER" ? 1 : 0;
          var bo = String(b.key || "").toUpperCase() === "OTHER" ? 1 : 0;
          if (ao !== bo) return ao - bo;
          return b.streams - a.streams;
        }).filter(function (r) {  // _NOOTHER 首页不展示「其他」聚合组
          return String(r.key || "").toUpperCase() !== "OTHER";
        });
        if (el.updAt) el.updAt.textContent = state.proxy.generated_at || "—";

        renderStats();
        renderRegions();

        // 账号状态条依赖 regions 长度，重新渲染一次
        renderAccount();
      })
      .catch(function (err) {
        el.grid.innerHTML =
          '<div class="empty" style="grid-column:1/-1"><h3>数据加载失败</h3><p>' +
          esc(err.message) +
          "</p></div>";
        if (el.stats) el.stats.innerHTML = "";
      });
  }

  boot();
})();
