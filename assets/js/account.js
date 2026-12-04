/* 订阅中心：公开订阅地址列表 */
(function () {
  "use strict";

  var el = {
    subList: document.getElementById("subList"),
    toast: document.getElementById("toast"),
  };

  var state = {
    subs: null,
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
    }, 2600);
  }

  function copyText(text, okMsg) {
    window.zzfCopy(text, {
      ok: function () {
        toast(okMsg || "已复制");
      },
      fail: function () {
        // 兜底：弹出手动复制面板，地址已全选好
        window.zzfCopySheet(text);
      },
    });
  }

  function baseUrl() {
    return location.origin + location.pathname.replace(/[^/]*$/, "");
  }

  /* ---------------------------------------------------------- 渲染 */

  function renderSubs() {
    if (!el.subList) return;  // _NOPAYFREE 免费订阅区已移除
    if (!state.subs) {
      el.subList.innerHTML = '<div class="empty-inline">订阅数据加载失败，请稍后刷新</div>';
      return;
    }
    var base = baseUrl();
    var all = state.subs.all || {};
    var items = [];

    // 订阅地址带有效期：data/public/sub/<到期日>/xxx.m3u，30 天后自动换新一批
    var expire = all.subExpire || state.subs.expire || "";
    var subPrefix =
      "data/public/sub/" + String(expire).replace(/-/g, "") + "/";
    if (!expire) subPrefix = "data/public/";

    // 全量订阅（公开）：只含全部地区，不含酒店源/港澳台
    items.push({
      key: "ALL",
      name: "全量订阅",
      isp: "全部地区合并（不含酒店源/港澳台/国外）",
      path: subPrefix + "all.m3u",
      channels: all.channels || 0,
      streams: all.streams || 0,
      big: true,
      rank: 1,
    });

    // 分地区订阅（公开）
    (state.subs.regions || []).forEach(function (r) {
      items.push({
        key: r.key,
        name: r.name,
        isp: r.isp,
        path: subPrefix + r.key + ".m3u",
        channels: r.channels,
        streams: r.streams,
        rank: 9,
      });
    });

    // 酒店源订阅（公开）
    if (all.hotelStreams) {
      items.push({
        key: "hotel",
        name: "酒店源",
        isp: "HLS 直连 · 不限地区",
        path: subPrefix + "hotel.m3u",
        channels: all.hotelChannels || 0,
        streams: all.hotelStreams || 0,
        rank: 4,
      });
    }

    // 港澳台订阅（公开）
    if (all.gangaotaiStreams) {
      items.push({
        key: "gangaotai",
        name: "港澳台",
        isp: "HLS 直连 · 大陆可播",
        path: subPrefix + "gangaotai.m3u",
        channels: all.gangaotaiChannels || 0,
        streams: all.gangaotaiStreams || 0,
        rank: 2,
      });
    }

    // 国外频道订阅（公开）：按国家分组
    if (all.intlStreams) {
      items.push({
        key: "intl",
        name: "国外频道",
        isp:
          "HLS 直连 · " +
          (all.intlCountries || 0) +
          " 国 · 按国家分组",
        path: subPrefix + "intl.m3u",
        channels: all.intlChannels || 0,
        streams: all.intlStreams || 0,
        rank: 3,
      });
    }

    // 排序：全量(1) → 港澳台(2) → 国外(3) → 酒店源(4) → 各省(9)
    // 独立分类是全国通用的，各省订阅只对本省有用，所以排后面
    items.sort(function (a, b) {
      var ra = a.rank || 9;
      var rb = b.rank || 9;
      if (ra !== rb) return ra - rb;
      return b.streams - a.streams;
    });

    el.subList.innerHTML = items
      .map(function (it) {
        var url = base + it.path;
        return (
          '<div class="sub-item">' +
          '<div class="sub-item-main">' +
          '<div class="sub-item-title">' +
          esc(it.name) +
          "</div>" +
          '<div class="sub-item-meta">' +
          esc(it.isp || "") +
          " · " +
          it.channels +
          " 频道 / " +
          it.streams +
          " 条" +
          (expire ? '<span class="sub-valid">有效期至 ' + esc(expire) + "</span>" : "") +
          "</div>" +
          '<input class="sub-item-url" type="text" readonly value="' +
          esc(url) +
          '" data-copy-url="' +
          esc(url) +
          '" title="点一下复制，长按也可选中">' +
          "</div>" +
          '<div class="sub-item-act">' +
          '<button class="btn btn-sm btn-primary" data-copy-url="' +
          esc(url) +
          '">复制</button>' +
          '<a class="btn btn-sm" href="' +
          esc(it.path) +
          '" download>下载</a>' +
          "</div>" +
          "</div>"
        );
      })
      .join("");
  }

  /* ---------------------------------------------------------- 交互 */

  if (el.subList) el.subList.addEventListener("click", function (e) {  // _NOPAYFREE
    var node = e.target.closest("[data-copy-url]");
    if (!node) return;
    var url = node.dataset.copyUrl;
    var item = node.closest(".sub-item");
    var urlInput = item && item.querySelector(".sub-item-url");
    var isBtn = node.tagName === "BUTTON";
    var oldTxt = isBtn ? node.textContent : "";
    function flash(txt) {
      if (!isBtn) return;
      node.textContent = txt;
      setTimeout(function () {
        node.textContent = oldTxt;
      }, 1500);
    }
    window.zzfCopy(url, {
      input: urlInput,
      anchor: urlInput,
      ok: function () {
        flash("已复制");
        window.zzfCopyBar("订阅地址已复制", url);
      },
      fail: function () {
        // 不再弹面板打断：只提示，地址就在上面，长按即可复制
        window.zzfCopyBar("没复制上，长按地址手动复制", url);
      },
    });
  });

  /* ---------------------------------------------------------- 启动 */

  fetch("data/public/channels.json", { cache: "no-cache" })
    .then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    })
    .then(function (d) {
      state.subs = { all: d.stats || {}, regions: d.regions || [], expire: (d.stats || {}).subExpire || "" };
      renderSubs();
    })
    .catch(function () {
      renderSubs();
    });
})();
