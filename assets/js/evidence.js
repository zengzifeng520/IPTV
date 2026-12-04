/* 验流证据链（_EVIDENCE）：每个频道 → 每条线路的验通时间 / 解码 / 吞吐证据 */
(function () {
  "use strict";
  var API = "/mcast/admin/api";
  var st = { q: "", f: "all", s: "issues", page: 1, size: 20, open: {}, last: null, busy: false };

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function p2(n) { return n < 10 ? "0" + n : "" + n; }
  function fmt(ts) {
    if (!ts) return "—";
    var d = new Date(ts * 1000);
    return p2(d.getMonth() + 1) + "-" + p2(d.getDate()) + " " + p2(d.getHours()) + ":" + p2(d.getMinutes());
  }
  function hm(m) {
    if (m == null) return "—";
    if (m < 1) return "刚刚";
    if (m < 60) return Math.round(m) + " 分钟前";
    if (m < 1440) return (m / 60).toFixed(1) + " 小时前";
    return (m / 1440).toFixed(1) + " 天前";
  }
  function chip(n, t, cls) {
    return '<div class="ev-chip ' + (cls || "") + '"><b>' + n + "</b><span>" + esc(t) + "</span></div>";
  }
  function label(f) {
    return { all: "全部", ok: "有可发线路", dead: "全无可发线路", single: "仅 1 条线路",
      uhd: "4K/8K", stale: "40 分钟内无验通", nodec: "有可发但解码未过关" }[f] || "全部";
  }

  function batch(d) {
    var s = d.summary || {};
    var h = '<div class="ev-batch">' +
      "<span>索引 <b>" + esc(s.index_at || "—") + "</b></span>" +
      "<span>验流 <b>" + esc(s.live_at || "—") + "</b>（" + (s.live_count || 0) + " 条通过）</span>" +
      "<span>订阅 <b>" + esc(s.sub_at || "—") + "</b></span>" +
      "<span>判死网关 <b>" + (s.dead_index_hosts || 0) + "</b>/" + (s.index_hosts || 0) + " 台</span>";
    if (s.stale_mode) h += '<span class="ev-warn">⚠ ' + esc(s.stale_hint || "") + "</span>";
    return h + "</div>";
  }

  function summary(d) {
    var s = d.summary || {};
    var h = '<div class="ev-sum">';
    h += chip(s.channels || 0, "个频道");
    h += chip(s.lines || 0, "条线路");
    h += chip(s.ok_lines || 0, "条可发布", "ok");
    h += chip(s.channels_ok || 0, "频道有可发线", "ok");
    h += chip(s.channels_dead || 0, "频道全无可发", "bad");
    h += chip(s.channels_dead_gw || 0, "线路全在死网关", "bad");
    h += chip(s.alive_gw_lines || 0, "条在活网关");
    h += chip(s.dead_gw_lines || 0, "条在死网关", "bad");
    h += chip(s.channels_single || 0, "频道只有 1 条", "warn");
    h += chip(s.mbps_ok || 0, "条吞吐≥" + (s.good_mbps || 6) + "M");
    h += "</div>";
    h += '<p class="ev-note">判定口径：<b>死网关不发</b>、<b>超 ' +
      (s.fresh_min || 40) + " 分钟未验通</b>不计入下方「可发」计数；" +
      "会员订阅实际只发布<b>最近 6 小时内验通</b>的线路，每频道最多 50 条（按新鲜度、码率降序）。" +
      "吞吐取自网关级测速、非单条线路（判死网关的量标 <b>*</b> 只是历史值）；解码结论标 <b>*</b> 表示来自更早一轮扫描。" +
      "4K/8K 频道正常发布，统一归入「🎬 4K-节目」分组，站长可按分组整体开关。" +
      "本表基于组播索引，不含酒店源与外部源仓库。</p>";
    return h;
  }

  function stateText(it) {
    if (it.state === "dead_gw") return "线路全在死网关";
    if (it.state === "never") return "从未验通";
    if (it.state === "stale") return "超 40 分钟无验通";
    return it.last ? "最近验通 " + hm(it.age) : "—";
  }

  function lineRow(l, i) {
    var dec, decCls;
    if (l.dec === true) { dec = "✔"; decCls = "ok"; }
    else if (l.dec === false) { dec = "✘"; decCls = "bad"; }
    else { dec = "—"; decCls = "mut"; }
    if (l.dec_src === "old" && l.dec !== null) dec += "*";

    var mb = "—", mbCls = "mut";
    if (l.mbps != null) {
      mb = (l.mbps >= 10 ? Math.round(l.mbps) : l.mbps) + " M";
      mbCls = l.dead ? "mut" : (l.mbps >= 6 ? "ok" : (l.mbps >= 3 ? "warn" : "bad"));
      if (l.dead) mb += "*";
    }

    return '<div class="ev-line' + (l.ok ? "" : " off") + '">' +
      '<span class="c-no">' + (i + 1) + "</span>" +
      '<span class="c-url" title="' + esc(l.u) + '">' + esc(l.u.replace(/^https?:\/\//, "")) +
      (l.rank ? '<em class="ev-rank">#' + l.rank + "</em>" : "") + "</span>" +
      '<span class="c-gw">' + esc(l.h) + "</span>" +
      '<span class="c-cnt">' + l.streak + "/" + l.fails + "</span>" +
      '<span class="c-time">' + (l.last
        ? "<b>" + fmt(l.last) + "</b><i>" + hm(l.age) + "</i>"
        : "<b>—</b><i>未验过</i>") + "</span>" +
      '<span class="c-dec ' + decCls + '">' + dec + "</span>" +
      '<span class="c-mb ' + mbCls + '">' + mb + "</span>" +
      '<span class="c-why ' + (l.ok ? "ok" : "bad") + '">' + esc(l.why) + "</span>" +
      "</div>";
  }

  var HEAD = '<div class="ev-line head"><span class="c-no">#</span><span>线路地址</span>' +
    "<span>网关</span><span>连/败</span><span>最后验通</span><span>解码</span><span>吞吐</span><span>结论</span></div>";

  function chCard(it) {
    var tags = '<span class="ev-tag">' + it.total + " 条</span>" +
      '<span class="ev-tag ' + (it.ok_n > 0 ? "ok" : "bad") + '">' +
      (it.ok_n > 0 ? "可发 " + it.ok_n : "0 条可发") + "</span>";
    if (it.state === "dead_gw") tags += '<span class="ev-tag bad">全在死网关</span>';
    else if (it.alive_n !== it.total) tags += '<span class="ev-tag">活网关 ' + it.alive_n + "</span>";
    if (it.dec_n || it.dec_no) tags += '<span class="ev-tag">解码 ' + it.dec_n + "✔ " + it.dec_no + "✘</span>";
    if (it.uhd) tags += '<span class="ev-tag">4K/8K</span>';
    if (it.total === 1) tags += '<span class="ev-tag warn">单线路</span>';

    var open = !!st.open[it.n];
    return '<div class="ev-ch" data-n="' + esc(it.n) + '">' +
      '<div class="ev-hd" data-toggle="1">' +
      '<span class="ev-ar">' + (open ? "▾" : "▸") + "</span>" +
      '<span class="ev-nm">' + esc(it.n) + "</span>" + tags +
      '<span class="ev-age">' + stateText(it) + (it.p ? " · " + esc(it.p) : "") + "</span>" +
      "</div>" +
      '<div class="ev-lines"' + (open ? "" : " hidden") + ">" + HEAD +
      it.lines.map(lineRow).join("") + "</div></div>";
  }

  function render(d) {
    st.last = d;
    var sum = el("evSum"), list = el("evList"), pager = el("evPager"), hint = el("evHint");
    if (sum) sum.innerHTML = batch(d) + summary(d);
    if (hint) hint.textContent = d.total + " 个频道 · " + label(d.filter);
    list.innerHTML = d.items.length
      ? d.items.map(chCard).join("")
      : '<div class="ev-empty">没有符合条件的频道</div>';

    var p = '<button class="btn" data-pg="prev"' + (d.page <= 1 ? " disabled" : "") + ">上一页</button>" +
      '<span class="ev-pg">第 ' + d.page + " / " + d.pages + " 页 · 共 " + d.total + " 个频道</span>" +
      '<button class="btn" data-pg="next"' + (d.page >= d.pages ? " disabled" : "") + ">下一页</button>" +
      '<select id="evSize" class="ev-sel">' +
      [20, 50, 100].map(function (n) {
        return '<option value="' + n + '"' + (n === d.size ? " selected" : "") + ">" + n + " 条/页</option>";
      }).join("") + "</select>";
    if (pager) pager.innerHTML = p;
  }

  function load() {
    if (st.busy) return;
    st.busy = true;
    var hint = el("evHint");
    if (hint) hint.textContent = "正在统计…";
    var qs = "?q=" + encodeURIComponent(st.q) + "&filter=" + st.f + "&sort=" + st.s +
      "&page=" + st.page + "&size=" + st.size;
    fetch(API + "/evidence" + qs, { cache: "no-store" })
      .then(function (r) {
        if (r.status === 401) {
          st.busy = false;
          if (hint) hint.innerHTML = '未登录，请先打开 <a href="admin.html">后台</a> 登录';
          return null;
        }
        return r.json();
      })
      .then(function (d) {
        st.busy = false;
        if (!d) return;
        if (!d.ok) { if (hint) hint.textContent = "读取失败：" + (d.error || "未知错误"); return; }
        render(d);
      })
      .catch(function (e) {
        st.busy = false;
        if (hint) hint.textContent = "网络错误：" + e.message;
      });
  }

  function bind() {
    var list = el("evList");
    list.addEventListener("click", function (e) {
      var hd = e.target.closest("[data-toggle]");
      if (!hd) return;
      var card = hd.parentNode;
      var name = card.getAttribute("data-n");
      var box = card.querySelector(".ev-lines");
      var ar = card.querySelector(".ev-ar");
      var nowOpen = !box.hidden;
      box.hidden = nowOpen;
      ar.textContent = nowOpen ? "▸" : "▾";
      if (nowOpen) delete st.open[name]; else st.open[name] = 1;
    });

    el("evPager").addEventListener("click", function (e) {
      var b = e.target.closest("[data-pg]");
      if (!b || b.disabled) return;
      st.page += (b.getAttribute("data-pg") === "next" ? 1 : -1);
      if (st.page < 1) st.page = 1;
      load();
    });
    el("evPager").addEventListener("change", function (e) {
      if (e.target.id !== "evSize") return;
      st.size = parseInt(e.target.value, 10) || 20;
      st.page = 1;
      load();
    });

    var inp = el("evSearch"), t = null;
    inp.addEventListener("input", function () {
      clearTimeout(t);
      t = setTimeout(function () { st.q = inp.value.trim(); st.page = 1; load(); }, 380);
    });
    inp.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { clearTimeout(t); st.q = inp.value.trim(); st.page = 1; load(); }
    });
    el("evFilter").addEventListener("change", function (e) { st.f = e.target.value; st.page = 1; load(); });
    el("evSort").addEventListener("change", function (e) { st.s = e.target.value; st.page = 1; load(); });
    el("evReload").addEventListener("click", function () { load(); });
  }

  function boot() {
    if (!el("evList")) return;
    if (location.hash.indexOf("#ch=") === 0) {
      try {
        var nm = decodeURIComponent(location.hash.slice(4));
        st.q = nm;
        st.open[nm] = 1;
        st.s = "name";            /* 直达某一个频道时按名字排，保证它排在第一条 */
        if (el("evSearch")) el("evSearch").value = nm;
        if (el("evSort")) el("evSort").value = "name";
      } catch (e) {}
    }
    if (!st._bound) { bind(); st._bound = true; }
    if (!st.last) load();
  }

  window.EV = { boot: boot, load: load };
})();
