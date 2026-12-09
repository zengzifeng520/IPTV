/* 前端部署在 GitHub Pages，接口与后台仍在源服务器。
   这里把页面里的 /mcast/ 相对地址统一指向源服务器，并给后台接口带上跨域 Cookie。 */
(function () {
  "use strict";

  var ORIGIN = "https://39-108-79-79.sslip.io";
  window.MCAST_ORIGIN = ORIGIN;

  /* 订阅地址单独用备案域名对外（接口/后台/支付仍走 ORIGIN，避免改动跨域 Cookie 行为） */
  var SUB_ORIGIN = "https://zifengai.cn";
  window.MCAST_SUB_ORIGIN = SUB_ORIGIN;

  function abs(u) {
    return typeof u === "string" && u.indexOf("/mcast/") === 0 ? ORIGIN + u : u;
  }

  var rawFetch = window.fetch;
  if (rawFetch) {
    window.fetch = function (input, init) {
      var url = typeof input === "string" ? input : (input && input.url) || "";
      if (url === "data/public/channels.json") {
        input = ORIGIN + "/mcast/api/site/channels.json";
        url = input;
      }
      if (url.indexOf("/mcast/") === 0) {
        init = init || {};
        if (url.indexOf("/mcast/admin/api") === 0 || url.indexOf("/mcast/pay/") === 0) {
          init.credentials = "include";
        }
        if (typeof input === "string") {
          input = ORIGIN + input;
        } else {
          try { input = new Request(ORIGIN + url, input); } catch (e) {}
        }
      }
      return rawFetch.call(this, input, init);
    };
  }

  function rewrite() {
    var nodes = document.querySelectorAll('[src^="/mcast/"], [href^="/mcast/"]');
    for (var i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      if (node.hasAttribute("src")) node.setAttribute("src", ORIGIN + node.getAttribute("src"));
      if (node.hasAttribute("href")) node.setAttribute("href", ORIGIN + node.getAttribute("href"));
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", rewrite);
  } else {
    rewrite();
  }

  document.addEventListener("click", function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href^="/mcast/"]') : null;
    if (a) a.setAttribute("href", ORIGIN + a.getAttribute("href"));
  }, true);
})();
