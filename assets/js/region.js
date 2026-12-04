/* 地区频道页：公开浏览各地区频道名与订阅文件 */
(function () {
  "use strict";

  var el = {
    badge: document.getElementById("tsBadge"),
    region: document.getElementById("tsRegion"),
    meta: document.getElementById("tsMeta"),
    side: document.getElementById("tsSide"),
    chips: document.getElementById("regionChips"),
    regionSub: document.getElementById("regionSub"),
    subSec: document.getElementById("subSec"),
    lockSec: document.getElementById("lockSec"),
    lockBody: document.getElementById("lockBody"),
    subTitle: document.getElementById("subTitle"),
    subDesc: document.getElementById("subDesc"),
    subTag: document.getElementById("subTag"),
    subUrl: document.getElementById("subUrl"),
    copySub: document.getElementById("copySub"),
    dlSub: document.getElementById("dlSub"),
    hostChips: document.getElementById("hostChips"),
    list: document.getElementById("list") || document.createElement("div"),  // _NOADDR 地址列表不再展示
    addrSub: document.getElementById("addrSub") || document.createElement("span"),
    filter: document.getElementById("filter") || document.createElement("input"),
    toast: document.getElementById("toast"),
    updAt: document.getElementById("updAt"),
    acctLink: document.getElementById("acctLink"),
  };

  var state = {
    user: null,
    proxy: null,
    regions: [],
    subs: null,
    regionKey: "",
    channels: [],
    filter: "",
    subPath: "",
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

  function copyText(text, okMsg) {
    window.zzfCopy(text, {
      ok: function () {
        window.zzfCopyBar(okMsg || "地址已复制", text);
      },
    });
  }

  function baseUrl() {
    return location.origin + location.pathname.replace(/[^/]*$/, "");
  }

  function hostLabel(h) {
    var p = String(h || "").split(":");
    var ip = p[0] || "";
    var seg = ip.split(".");
    var short = seg.length === 4 ? seg.slice(-2).join(".") : ip;
    return short + (p[1] ? ":" + p[1] : "");
  }

  function regionByKey(key) {
    for (var i = 0; i < state.regions.length; i++) {
      if (state.regions[i].key === key) return state.regions[i];
    }
    return null;
  }

  function subByKey(key) {
    var arr = (state.subs && state.subs.regions) || [];
    for (var i = 0; i < arr.length; i++) {
      if (arr[i].key === key) return arr[i];
    }
    return null;
  }

  var THUMB =
    '<svg class="ico-thumb" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">' +
    '<path d="M12 3.4a4.4 4.4 0 1 1 0 8.8 4.4 4.4 0 0 1 0-8.8Z"/>' +
    '<path d="M12 13.6c-4.1 0-7.4 2.2-7.4 4.9v1.7h14.8v-1.7c0-2.7-3.3-4.9-7.4-4.9Z"/>' +
    "</svg>";

  /* ---------------------------------------------------------- 渲染 */

  /** 公开地址表：data/public/urls/<地区>.json，任何人都能拿 */
  function loadUrls(key) {
    return;  /* _DATASTOP 地址表已下线，页面只显示频道名与条数 */
  }

  function renderSummary() {
    var r = regionByKey(state.regionKey);
    var name = r ? r.name : "—";
    var nChan = state.channels.length;
    var nStream = r ? r.streams || 0 : 0;
    var nHost = r ? (r.hosts || []).length : 0;

    el.badge.textContent = (r && r.isp) ? r.isp : "频道";
    el.badge.className = "ts-badge is-ok";
    el.region.textContent = name;
    el.meta.innerHTML =
      "<span>" +
      nChan +
      " 个频道</span><span>" +
      nStream +
      " 条地址</span><span>" +
      nHost +
      " 台中转服务器</span>";

    el.side.innerHTML =
      '<span class="ts-side-tip">公开频道列表</span>' +
      '<a class="btn btn-primary" href="account.html">订阅中心</a>';
  }

  function renderChips() {
    var html = state.regions
      .map(function (r) {
        var active = r.key === state.regionKey;
        return (
          '<button class="chip' +
          (active ? " active" : "") +
          '" data-r="' +
          esc(r.key) +
          '">' +
          esc(r.name) +
          '<span class="n">' +
          (r.channels || 0) +
          "</span></button>"
        );
      })
      .join("");

    el.chips.innerHTML = html;
    el.regionSub.textContent =
      "全部 " + state.regions.length + " 个地区，频道名免费浏览";
  }

  function renderSubscribe() {
    // 订阅引导卡已隐藏；公开订阅文件直接通过 data/public/ 获取
    state.subPath = "";
    if (el.subSec) el.subSec.hidden = true;
  }

  function renderList() {
    var q = state.filter.trim().toLowerCase();
    var list = q
      ? state.channels.filter(function (c) {
          return (
            c.display.toLowerCase().indexOf(q) >= 0 ||
            c.key.toLowerCase().indexOf(q) >= 0 ||
            (c.type || "").indexOf(q) >= 0
          );
        })
      : state.channels;

    var r = regionByKey(state.regionKey);
    var scope = r ? r.name + " · " : "";
    el.addrSub.textContent = q
      ? scope + "匹配 " + list.length + " 个频道"
      : scope + "共 " + state.channels.length + " 个频道";

    if (!list.length) {
      el.list.innerHTML = '<div class="empty" style="grid-column:1/-1"><h3>没有匹配的频道</h3><p>换个关键词试试</p></div>';
      return;
    }

    // _NAMEONLY 只输出频道名，不含播放地址、类型、条数
    el.list.innerHTML = list
      .map(function (c) {
        return (
          '<div class="ch-item" data-key="' +
          esc(c.key) +
          '"><span class="ch-nm">' +
          esc(c.display) +
          "</span></div>"
        );
      })
      .join("");
  }

  /* ---------------------------------------------------------- 地区切换 */

  function applyRegion(key) {
    var r = regionByKey(key);
    if (!r) {
      toast("地区不存在");
      return false;
    }

    state.regionKey = key;

    // 公开目录里只有名字和条数；完整订阅文件在 data/public/ 下
    state.channels = (state.pub.channels || [])
      .filter(function (ch) {
        return ch.regions && ch.regions[key];
      })
      .map(function (ch) {
        return {
          key: ch.key,
          display: ch.display,
          type: ch.type,
          n: ch.regions[key],
          streams: [],
        };
      });
    state.urls = null;

    renderSummary();
    renderChips();
    renderSubscribe();
    renderList();

    loadUrls(key);

    var url = new URL(location.href);
    url.searchParams.set("r", key);
    url.searchParams.delete("c");
    history.replaceState(null, "", url);
    return true;
  }

  /* ---------------------------------------------------------- 交互 */

  el.chips.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-r]");
    if (!btn) return;
    applyRegion(btn.dataset.r);
  });

  el.list.addEventListener("click", function (e) {
    var btn = e.target.closest(".line-copy");
    if (!btn) return;
    e.preventDefault();
    copyText(btn.dataset.url, "播放地址已复制");
  });

  el.copySub.addEventListener("click", function () {
    if (!state.subPath) return toast("订阅地址不可用");
    copyText(baseUrl() + state.subPath, "订阅地址已复制");
  });

  var ft = 0;
  el.filter.addEventListener("input", function () {
    clearTimeout(ft);
    ft = setTimeout(function () {
      state.filter = el.filter.value;
      renderList();
    }, 150);
  });

  /* ---------------------------------------------------------- 启动 */

  function fail(msg, detail) {
    // _NOADDR 列表已隐藏，错误提示改到可见的引导卡片
    if (el.subSec) el.subSec.hidden = true;
    el.list.innerHTML =
      '<div class="empty" style="grid-column:1/-1"><h3>' + esc(msg) + '</h3><p>' +
      esc(detail || "") + '</p></div>';
  }

  function boot() {
    state.user = window.IVAUTH.user();
    var params = new URLSearchParams(location.search);
    el.acctLink.innerHTML = "<span>订阅中心</span>";
    el.acctLink.href = "account.html";

    // 公开目录：含地区与频道统计
    fetch("data/public/channels.json", { cache: "no-cache" })
      .then(function (r) {
        if (!r.ok) throw new Error("channels.json HTTP " + r.status);
        return r.json();
      })
      .then(function (pub) {
        state.pub = pub;
        state.regions = (pub.regions || []).slice().sort(function (a, b) {
          // _OTHERLAST 「其他」聚合组固定排最后
          var ao = String(a.key || "").toUpperCase() === "OTHER" ? 1 : 0;
          var bo = String(b.key || "").toUpperCase() === "OTHER" ? 1 : 0;
          if (ao !== bo) return ao - bo;
          return (b.n || 0) - (a.n || 0);
        });
        state.subs = { all: pub.stats || {}, regions: pub.regions || [] };
        state.proxy = { stats: pub.stats || {}, generated_at: pub.generated_at };

        if (el.updAt) el.updAt.textContent = pub.generated_at || "—";

        if (!state.regions.length) return fail("地区数据为空", "请稍后刷新重试");

        // 地区全部可浏览，优先用 URL 指定的地区
        var want = params.get("r");
        var target = want && regionByKey(want) ? want : state.regions[0].key;

        applyRegion(target);

        // 从首页带过来的频道，自动展开
        var chKey = params.get("c");
        if (chKey) {
          var hit = null;
          var chs = el.list.querySelectorAll(".addr-item");
          for (var i = 0; i < chs.length; i++) {
            if (chs[i].dataset.key === chKey) {
              hit = chs[i];
              break;
            }
          }
          if (hit) {
            hit.open = true;
            hit.scrollIntoView({ behavior: "smooth", block: "center" });
          }
        }
      })
      .catch(function (err) {
        fail("数据加载失败", err.message);
      });
  }

  boot();
})();
