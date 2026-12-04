#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""组播源查询接口 — 单文件 HTTP 服务（只用标准库，任何 Linux 都能跑）。

与 gateway/mcast_api.js（Cloudflare Worker）同一套路由和参数，方便本地/自建互换：

  GET /api/health
  GET /api/regions
  GET /api/nodes?region=CQ&isp=电信
  GET /api/multicast?region=CQ&q=CCTV&format=m3u&limit=500

数据：build_api_index.py 生成的 mcast_index.json，按 mtime 自动热加载，
所以定时任务覆盖文件后不用重启。

运行：
  MCAST_PORT=8090 MCAST_INDEX=/opt/mcast-api/data/mcast_index.json python3 mcast_server.py
  APP_TOKEN=xxx   # 可选，设了就要带 X-App-Auth 头
"""
from __future__ import annotations

import asyncio
import fcntl
import gzip
import hashlib
import json
import re
import os
import subprocess
import shutil
import socket
import sys
import threading
import time
import urllib.error

import requests
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date, datetime, timedelta, timezone
BJT = timezone(timedelta(hours=8))

def _auto_useproxy(qs, now=None):  # _AUTOPEAK 订阅链接按时段自动选线路
    """默认链接（不带参数）按时段选线路：hour >= MCAST_PROXY_FROM_HOUR 走中转。
    ?proxy=1 强制中转，?direct=1 强制直连（给排障用）。

    2026-11-28：直连分支会把用户 302 到源站真实地址，实测多为境外域名
    （family-ph.vividnian.com 等）或跨省 udpxy，国内播放端拉不动 → 卡顿。
    故默认起始小时从 18 改为 0，即全天中转。要恢复原来的「白天直连、晚高峰中转」，
    把环境变量 MCAST_PROXY_FROM_HOUR 设为 18 即可，不用改代码。"""
    def _v(k):
        x = qs.get(k)
        if isinstance(x, list):
            return (x or [""])[-1]
        return x or ""
    if _v("proxy") == "1":
        return True
    if _v("direct") == "1":
        return False
    try:
        _from = int(os.environ.get("MCAST_PROXY_FROM_HOUR", "0"))
    except Exception:
        _from = 0
    return (now or datetime.now(BJT)).hour >= _from

from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse, urlsplit

PORT = int(os.environ.get("MCAST_PORT", "8090"))
BIND = os.environ.get("MCAST_BIND", "127.0.0.1")
try:
    import epglogo as _el   # 台标 + EPG（2026-11-27）
except Exception:
    _el = None
INDEX_PATH = Path(os.environ.get("MCAST_INDEX", "/opt/mcast-api/data/mcast_index.json"))
EXT_PATH = Path("/opt/mcast-api/data/ext_index.json")   # 809899 专用库，与数数采集分开
ADMIN_FILE = Path("/opt/mcast-api/data/admin.json")
USERS_FILE = Path("/opt/mcast-api/data/users.json")
ORDERS_FILE = Path("/opt/mcast-api/data/orders.json")  # _PAYORDER 付费订阅订单
VISITS_FILE = Path("/opt/mcast-api/data/visits.json")
_VISIT_BUF: dict[str, dict[str, int]] = {}
_VISIT_LOCK = threading.Lock()


def visit_hit(ip: str, uri: str):
    """按天累计访问（只存计数，不存原始日志），用于访问统计面板。"""
    if not ip:
        return
    day = datetime.now(BJT).strftime("%Y-%m-%d")
    with _VISIT_LOCK:
        d = _VISIT_BUF.setdefault(day, {})
        d[ip] = d.get(ip, 0) + 1


def visits_flush():
    with _VISIT_LOCK:
        if not _VISIT_BUF:
            return
        try:
            try:
                data = json.loads(VISITS_FILE.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            for day, ips in _VISIT_BUF.items():
                rec = data.setdefault(day, {})
                for ip, n in ips.items():
                    rec[ip] = rec.get(ip, 0) + n
            # 只保留最近 180 天
            for k in sorted(data)[:-180]:
                data.pop(k, None)
            VISITS_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            _VISIT_BUF.clear()
        except Exception as e:
            print(f"[visits] flush 失败 {type(e).__name__}", flush=True)


def visits_loop():
    while True:
        time.sleep(30)
        visits_flush()
_ADMIN_SESS: dict[str, float] = {}
SESS_FILE = Path("/opt/mcast-api/data/admin_sessions.json")


def _sess_load():
    try:
        _ADMIN_SESS.update({k: float(v) for k, v in
                            json.loads(SESS_FILE.read_text(encoding="utf-8")).items()})
    except Exception:
        pass


def _sess_save():
    try:
        now = time.time()
        keep = {k: v for k, v in _ADMIN_SESS.items() if v > now}
        SESS_FILE.write_text(json.dumps(keep), encoding="utf-8")
    except Exception:
        pass
_LISTTICK: dict[str, tuple] = {}   # _LISTTICK 短票据：绕开浏览器 Path 残留导致 cookie 不随导航发送


def _ticket_issue(to: str, ttl: int = 300) -> str:
    k = hashlib.sha256((to + os.urandom(8).hex()).encode()).hexdigest()[:24]
    _LISTTICK[k] = (time.time() + ttl, to)
    return k


def _ticket_ok(qs: dict, path: str) -> bool:
    k = (qs or {}).get("k") or ""
    v = _LISTTICK.get(k)
    if not v:
        return False
    exp, to = v
    return exp >= time.time() and to == path


_LIST_LOGIN_HTML = '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>源仓库 · 登录</title>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0f1115;color:#e6e8ee;font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;padding:24px}
.box{width:100%;max-width:340px;background:#171a21;border:1px solid rgba(255,255,255,.08);border-radius:16px;padding:26px}
h1{margin:0 0 4px;font-size:19px}
p.sub{margin:0 0 18px;color:#8b93a7;font-size:13px}
input{width:100%;height:44px;border-radius:10px;border:1px solid rgba(255,255,255,.12);background:#0f1115;color:#e6e8ee;padding:0 14px;font-size:15px;outline:none}
input:focus{border-color:#3b82f6}
button{width:100%;height:44px;margin-top:12px;border:0;border-radius:10px;background:#2563eb;color:#fff;font-size:15px;font-weight:600;cursor:pointer}
button:disabled{opacity:.6}
#msg{margin:10px 0 0;min-height:20px;font-size:13px;color:#f87171}
</style></head><body>
<div class="box"><h1>源仓库</h1><p class="sub">此页需要后台密码</p>
<input id="pw" type="password" placeholder="后台密码" autocomplete="current-password">
<button id="go" type="button">进入</button><p id="msg"></p></div>
<script>
var pw=document.getElementById("pw"),msg=document.getElementById("msg"),go=document.getElementById("go");
function submit(){
  if(!pw.value){msg.textContent="请输入密码";return;}
  go.disabled=true;msg.style.color="#8b93a7";msg.textContent="登录中…";
  fetch("/mcast/admin/api/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({password:pw.value}),credentials:"same-origin"})
  .then(function(r){return r.json()})
  .then(function(d){
    if(!d.ok){msg.style.color="#f87171";msg.textContent=d.error||"密码错误";go.disabled=false;return;}
    return fetch("/mcast/admin/api/listticket?to=/mcast/list",{credentials:"same-origin"})
      .then(function(r){return r.json()})
      .then(function(t){location.replace("/mcast/list"+(t&&t.k?("?k="+encodeURIComponent(t.k)):""));});
  })
  .catch(function(){msg.style.color="#f87171";msg.textContent="网络错误，请重试";go.disabled=false;});
}
go.addEventListener("click",submit);
pw.addEventListener("keydown",function(e){if(e.key==="Enter")submit();});
</script></body></html>
'''


_JOBS: dict[str, dict] = {}
_JOB_SEQ = [0]
JOB_DEFS = {
    "verify": (["python3", "build_subs.py", "--workers", "300"], "验流 + 生成订阅"),
    "subs":   (["python3", "build_subs.py", "--no-verify"], "仅重建订阅"),
    "rate":   (["python3", "scan_rate.py"], "吞吐测速"),
    "decode": (["python3", "scan_decode.py"], "解码检测"),
    "ext":    (["python3", "ext_fetch.py"], "同步 809899"),
    "report": (["python3", "slice_report.py"], "生成日报"),
}


def admin_password() -> str:
    try:
        return (json.loads(ADMIN_FILE.read_text(encoding="utf-8")).get("password") or "").strip()
    except Exception:
        ADMIN_FILE.parent.mkdir(parents=True, exist_ok=True)
        ADMIN_FILE.write_text(json.dumps({"password": "admin123"}, ensure_ascii=False), encoding="utf-8")
        return "admin123"


def run_job(name: str) -> str:
    """后台跑一个任务，返回 job id。任务输出进内存，前端轮询。"""
    cmd, label = JOB_DEFS[name]
    _JOB_SEQ[0] += 1
    jid = f"{name}-{_JOB_SEQ[0]}"
    _JOBS[jid] = {"id": jid, "name": name, "label": label, "status": "running",
                  "out": "", "start": time.time()}

    def worker():
        try:
            pr = subprocess.run(cmd, cwd="/opt/mcast-api", capture_output=True,
                                text=True, timeout=1800)
            _JOBS[jid]["out"] = ((pr.stdout or "") + (pr.stderr or ""))[-4000:]
            _JOBS[jid]["status"] = "done" if pr.returncode == 0 else "error"
        except Exception as e:
            _JOBS[jid]["status"] = "error"
            _JOBS[jid]["out"] = f"{type(e).__name__}: {e}"
        if name in ("verify", "subs", "rate", "decode"):
            try:
                load_index(force=True)
            except Exception:
                pass

    threading.Thread(target=worker, daemon=True).start()
    return jid
_EXT_LOCK = threading.Lock()
DOC_PATH = Path(os.environ.get("MCAST_DOC", "/opt/mcast-api/doc.html"))
SITE_PATH = Path(os.environ.get("MCAST_SITE", "/opt/mcast-api/site.html"))
EXTRA_PATH = Path(os.environ.get("MCAST_EXTRA", "/opt/mcast-api/data/mcast_extra.json"))
STATIC_DIR = Path(os.environ.get("MCAST_STATIC", "/opt/mcast-api/static"))
CODEC_PATH = Path(os.environ.get("MCAST_CODEC", "/opt/mcast-api/data/codec.json"))
SPEED_PATH = Path(os.environ.get("MCAST_SPEED", "/opt/mcast-api/data/speed.json"))
STATE_PATH = Path(os.environ.get("MCAST_STATE", "/opt/mcast-api/data/nodes_state.json"))
CTYPES = {".mp4": "video/mp4", ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
          ".m3u": "audio/x-mpegurl; charset=utf-8", ".m3u8": "application/vnd.apple.mpegurl; charset=utf-8",
          ".txt": "text/plain; charset=utf-8", ".json": "application/json; charset=utf-8",
          ".webmanifest": "application/manifest+json; charset=utf-8",
          ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}
APP_TOKEN = os.environ.get("APP_TOKEN", "")
# 默认不压缩：反向代理（nginx/宝塔）通常自带 gzip，两边都压会变成双重 gzip，浏览器解一层就是乱码。
GZIP = os.environ.get("MCAST_GZIP", "0") == "1"

STATS_PATH = Path(os.environ.get("MCAST_STATS", "/opt/mcast-api/data/api_stats.json"))
TOKEN_PATH = Path(os.environ.get("MCAST_TOKENS", "/opt/mcast-api/data/tokens.json"))
GEN_PATH = Path(os.environ.get("MCAST_GEN", "/opt/mcast-api/gen.html"))
APP_PATH = Path(os.environ.get("MCAST_APP", "/opt/mcast-api/app.html"))
QUOTA_PER_DAY = int(os.environ.get("MCAST_QUOTA", "10"))
TOKEN_DAYS = 30
_lock = threading.Lock()
_cnt_lock = threading.Lock()
_cnt = {"day": "", "today": {"list": 0, "detail": 0, "bot": 0},
        "total": {"list": 0, "detail": 0, "bot": 0}, "dirty": False}


def _load_cnt():
    try:
        d = json.loads(STATS_PATH.read_text(encoding="utf-8"))
        _cnt.update({k: d.get(k, _cnt[k]) for k in ("day", "today", "total")})
    except Exception:
        pass


def _flush_cnt():
    try:
        STATS_PATH.write_text(json.dumps(
            {"day": _cnt["day"], "today": _cnt["today"], "total": _cnt["total"]},
            ensure_ascii=False), encoding="utf-8")
        _cnt["dirty"] = False
    except Exception:
        pass


def _m3u_groups(txt: str):  # _GRPSUB
    """统计 m3u 里的分组与条目数"""
    from collections import Counter
    c, g = Counter(), ""
    for ln in txt.splitlines():
        if ln.startswith("#EXTINF"):
            m = re.search(r'group-title="([^"]*)"', ln)
            g = m.group(1) if m else ""
            if g:
                c[g] += 1
    return list(c.items())


def _allowed_groups(me):
    """None = 不限制；list = 只保留这些分组"""
    if not isinstance(me, dict):
        return None
    g = me.get("groups")
    if isinstance(g, list):
        return [str(x) for x in g]
    return None


def _filter_m3u_by_groups(txt: str, allowed):  # _GRPSUB 过滤订阅内容
    if allowed is None:
        return txt
    keep = set(allowed)
    out, ok = [], True
    for ln in txt.splitlines():
        if ln.startswith("#EXTINF"):
            m = re.search(r'group-title="([^"]*)"', ln)
            g = m.group(1) if m else ""
            ok = (g in keep) or g.startswith("📅") or g.startswith("🕒")
            if ok:
                out.append(ln)
        elif ln.startswith("#"):
            if ln.strip().upper().startswith("#EXTM3U"):
                out.append(ln)
        elif ln.strip():
            if ok:
                out.append(ln)
    return "\n".join(out) + "\n"


def _member_tag(u, tok):  # _MEMTAG 订阅头只显示用户标识（名字），不带手机号
    u = u or {}
    nm = str(u.get("name") or "").strip()
    if nm:
        return nm
    return "ID " + str(tok or "")[:6]


def _client_ip(handler) -> str:
    for k in ("X-Real-IP", "X-Forwarded-For"):
        v = handler.headers.get(k)
        if v:
            return v.split(",")[0].strip()
    return handler.client_address[0]


_SORT_TBL = {"at": 0.0, "sp": {}, "lat": {}}


def _sort_tables():
    """url_speed.json(实测带宽) + url_lat.json(验流耗时)，60 秒缓存。

    /sub/ 每次请求都会拼 m3u，两个文件加起来 200KB 左右，不能每次都读盘。
    """
    now = time.time()
    if now - (_SORT_TBL.get("at") or 0) < 60 and _SORT_TBL.get("sp") is not None:
        return _SORT_TBL["sp"], _SORT_TBL["lat"]
    sp, lt = {}, {}
    try:
        sp = json.loads(Path("/opt/mcast-api/data/url_speed.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    try:
        lt = json.loads(Path("/opt/mcast-api/data/url_lat.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    _SORT_TBL.update({"at": now, "sp": sp, "lat": lt})
    return sp, lt


def _line_rank(sp, lat):
    """频道内线路排序键：实测带宽降序 → 验流耗时升序 → 无数据垫底。"""
    def k(u: str):
        v = sp.get(u)
        if v is not None:
            try:
                return (0, -float(v), 0.0)
            except (TypeError, ValueError):
                pass
        t = lat.get(u)
        if t is not None:
            try:
                return (1, 0.0, float(t))
            except (TypeError, ValueError):
                pass
        return (2, 0.0, 9e9)
    return k


def _load_tokens() -> dict:
    try:
        return json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_tokens(d: dict):
    try:
        TOKEN_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def gen_token(ip: str) -> dict:
    """每个 IP 每天最多生成 3 次，token 有效 30 天。"""
    d = _load_tokens()
    today = date.today().isoformat()
    rec = d.setdefault(today, {})
    made = [t for t, v in rec.items() if v.get("ip") == ip]
    if len(made) >= QUOTA_PER_DAY:
        return {"ok": False, "error": "quota_exceeded", "used": len(made),
                "remaining": 0, "tokens": made}
    raw = f"{ip}|{today}|{time.time()}|mcast"
    tok = hashlib.sha1(raw.encode()).hexdigest()[:20]
    rec[tok] = {"ip": ip, "created": datetime.now(BJT).isoformat(timespec="seconds"),
                "hits": 0}
    _save_tokens(d)
    return {"ok": True, "token": tok, "ip": ip, "day": today,
            "used": len(made) + 1, "remaining": QUOTA_PER_DAY - len(made) - 1}


def token_info(ip: str, tok: str = "") -> dict:
    d = _load_tokens()
    today = date.today().isoformat()
    rec = d.get(today, {})
    mine = {t: v for t, v in rec.items() if v.get("ip") == ip}
    out = {"ip": ip, "day": today, "used": len(mine),
           "remaining": max(QUOTA_PER_DAY - len(mine), 0)}
    if tok and tok in rec:
        out["token"] = tok
        out["created"] = rec[tok]["created"]
        out["hits"] = rec[tok].get("hits", 0)
        out["url"] = f"/mcast/sub/{tok}.m3u"
    # 今天该 IP 生成过的所有 token，方便「查看授权」页直接列出来
    out["list"] = [{"token": t, "url": f"/mcast/sub/{t}.m3u",
                    "created": v.get("created"), "hits": v.get("hits", 0)}
                   for t, v in sorted(mine.items(), key=lambda kv: kv[1].get("created") or "")]
    return out


def _tick(kind: str):
    """kind: list（列表/健康检查）或 detail（单网关详情、兼容接口）"""
    today = date.today().isoformat()
    with _cnt_lock:
        if _cnt["day"] != today:
            _cnt["day"] = today
            _cnt["today"] = {"list": 0, "detail": 0, "bot": 0}
        _cnt["today"][kind] = _cnt["today"].get(kind, 0) + 1
        _cnt["total"][kind] = _cnt["total"].get(kind, 0) + 1
        _cnt["dirty"] = True
        if _cnt["total"][kind] % 10 == 0:
            _flush_cnt()
_cache = {"mtime": 0.0, "data": None, "etag": "", "raw": b""}


def load_index(force: bool = False) -> dict:
    """热加载主索引 + 附加索引（酒店/港澳台/国际），返回合并后的视图。"""
    with _lock:
        try:
            mtime = INDEX_PATH.stat().st_mtime
        except OSError:
            raise RuntimeError(f"索引文件不存在: {INDEX_PATH}")
        try:
            mtime_e = EXTRA_PATH.stat().st_mtime
        except OSError:
            mtime_e = 0.0

        try:
            mtime_s = STATE_PATH.stat().st_mtime
        except OSError:
            mtime_s = 0.0
        key = (mtime, mtime_e, mtime_s)
        if force or key != _cache["mtime"] or _cache["data"] is None:
            main = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
            # 2026-11-27 停用酒店/港澳台/国际源：只保留组播，附加索引不再合并
            extra = {"nodes": [], "channels": []}

            try:
                codec = json.loads(CODEC_PATH.read_text(encoding="utf-8"))
            except Exception:
                codec = {}
            try:
                speed = json.loads(SPEED_PATH.read_text(encoding="utf-8"))
            except Exception:
                speed = {}
            try:
                st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            except Exception:
                st = {}
            nodes = [{**n, "t": n.get("t") or "multicast",
                      **(codec.get(n.get("h")) or {}), **(speed.get(n.get("h")) or {}),
                      **({"fs": st[n.get("h")].get("first_seen"),
                          "days": _safe_days(st[n.get("h")].get("first_seen")),
                          "fails": st[n.get("h")].get("fails", 0),
                          "lo": (st[n.get("h")].get("last_ok") or "").replace("T", " ")[:19]}
                         if st.get(n.get("h")) else {})}
                     for n in (main.get("nodes") or [])]
            channels = [{**c, "t": c.get("t") or "multicast"} for c in (main.get("channels") or [])]
            nodes += [{**n, "t": n.get("t") or "hotel"} for n in (extra.get("nodes") or [])]
            channels += [{**c, "t": c.get("t") or "hotel"} for c in (extra.get("channels") or [])]

            # 主索引和附加索引都要套状态，否则酒店/国际源永远显示"未验证"
            for n in nodes:
                v = st.get(n.get("h"))
                if not v:
                    continue
                n.update({"fs": v.get("first_seen"), "days": _safe_days(v.get("first_seen")),
                          "fails": v.get("fails", 0),
                          "lo": (v.get("last_ok") or "").replace("T", " ")[:19]})

            gmap: dict[str, str] = {}
            for c in channels:
                hh = c.get("h")
                if hh and hh not in gmap and c.get("g"):
                    gmap[hh] = c["g"]
            for n in nodes:
                n["pn"] = norm_prov(n.get("pn"))
                # 地区没识别出来的，从频道分组名里再猜一次：
                # 「四川雅安组播 四川电信」→ pn=四川, isp=四川电信
                if (not n.get("pn") or n.get("pn") in ("未知", "其他")) and gmap.get(n.get("h")):
                    _g = gmap[n.get("h")]
                    _m = re.match(r"([\u4e00-\u9fa5]{2,4}?)(?:市|[\u4e00-\u9fa5]{0,3})组播\s*(.*)$", _g)
                    if _m:
                        _guess = norm_prov(_m.group(1))
                        if _guess and _guess != "未知":
                            n["pn"] = _guess
                        if not n.get("isp") and _m.group(2):
                            n["isp"] = _m.group(2).strip()

                # 标签统一按「地区 + 类型 + 运营商」生成。
                # 之前用频道分组名兜底，会出现「喜视频道」这种把分组名当网关名的错位。
                _pn = (n.get("pn") or "").strip()
                _isp = (n.get("isp") or "").strip()
                _n = n.get("c") or 0
                if _isp.upper() == "HLS" or (_n and _n <= 5):
                    # 单频道/少量频道的网络源，不是运营商组播网关
                    n["label"] = f"{_pn}{'单源' if _pn else '网络源'} · {_isp or 'HLS'}"
                else:
                    n["label"] = f"{_pn}组播 {_isp}".strip()
            for n in nodes:
                # 状态只表达"能不能播"；"何时上线"由 fs 那一列单独表达，两者不混
                # 连续失败 3 次、且距上次成功超过 2 小时，才判失效——
                # 晚高峰跨网拥塞会让机器短暂全灭，2 小时宽限能避免误杀。
                _fails = n.get("fails", 0)
                _lo = n.get("lo") or ""
                _stale = True
                if _lo:
                    try:
                        _t = datetime.strptime(_lo[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJT)
                        _stale = (datetime.now(BJT) - _t).total_seconds() > 7200
                    except Exception:
                        _stale = True
                n["st"] = "暂时失效" if (_fails >= 3 and _stale) else "正常"
                # 2026-11-27：刚采集、还没验流的网关 days 为空，老逻辑判成"不是新节点"，
                # 结果新网关排到最后一页、标签显示"正常"，页面看不到新增。无记录也算新。
                _d = n.get("days")
                n["new"] = (_d is None) or (_d <= 1 and n.get("fails", 0) < 3)

            regions: dict[tuple, dict] = {}
            for n in nodes:
                k = (n.get("p"), n.get("pn"), n.get("isp"), n.get("t"))
                r = regions.setdefault(k, {"code": n.get("p"), "name": n.get("pn"),
                                           "isp": n.get("isp") or "", "type": n.get("t"),
                                           "nodes": 0, "channels": 0})
                r["nodes"] += 1
                r["channels"] += n.get("c") or 0

            allowed: set[str] = set()
            for c in channels:
                try:
                    uu = urlsplit(c.get("u") or "")
                    if uu.hostname:
                        allowed.add(f"{uu.hostname}:{uu.port or (443 if uu.scheme == 'https' else 80)}")
                except Exception:
                    pass

            types: dict[str, int] = {}
            for c in channels:
                types[c["t"]] = types.get(c["t"], 0) + 1

            data = {
                "generated_at": main.get("generated_at"),
                "regions": sorted(regions.values(), key=lambda x: -x["channels"]),
                "nodes": nodes,
                "channels": channels,
                "stats": {"nodes": len(nodes),
                          "channels": len({c.get("n") for c in channels}),
                          "streams": len(channels),
                          "regions": len({(r["name"], r["isp"]) for r in regions.values()}),
                          "types": types},
                "allowed": allowed,
            }
            _cache.update({"mtime": key, "data": data,
                           "etag": hashlib.md5(json.dumps(types, sort_keys=True).encode()).hexdigest()})
            print(f"[mcast] 载入 {len(nodes)} 台 / {len(channels)} 条"
                  f"（附加 {len(extra.get('channels') or [])} 条）", flush=True)
        return _cache["data"]


PROVS = ["北京","天津","河北","山西","内蒙古","辽宁","吉林","黑龙江","上海","江苏","浙江","安徽",
         "福建","江西","山东","河南","湖北","湖南","广东","广西","海南","重庆","四川","贵州",
         "云南","西藏","陕西","甘肃","青海","宁夏","新疆","台湾","香港","澳门","国际"]


def norm_prov(s: str) -> str:
    """把「河南郑州」这种归并成「河南」，保证按省筛选不漏。"""
    s = str(s or "").strip()
    for p in PROVS:
        if s.startswith(p):
            return p
    return s or "未知"


_PCODE = {"北京": "BJ", "天津": "TJ", "河北": "HE", "山西": "SX", "内蒙古": "NM", "辽宁": "LN",
          "吉林": "JL", "黑龙江": "HL", "上海": "SH", "江苏": "JS", "浙江": "ZJ", "安徽": "AH",
          "福建": "FJ", "江西": "JX", "山东": "SD", "河南": "HA", "湖北": "HB", "湖南": "HN",
          "广东": "GD", "广西": "GX", "海南": "HI", "重庆": "CQ", "四川": "SC", "贵州": "GZ",
          "云南": "YN", "西藏": "XZ", "陕西": "SN", "甘肃": "GS", "青海": "QH", "宁夏": "NX",
          "新疆": "XJ"}
_EXT_CACHE = {"mtime": None, "ch": [], "nodes": {}}


def _ext_index():
    """_SRCJOIN 读 809899 源仓库索引（ext_index.json），按 mtime 缓存。
    该库节点只有 region（如「广东省 广东电信」），这里补上省份码，方便按省筛选。"""
    try:
        m = EXT_PATH.stat().st_mtime
    except OSError:
        return [], {}
    if _EXT_CACHE["mtime"] == m:
        return _EXT_CACHE["ch"], _EXT_CACHE["nodes"]
    try:
        d = json.loads(EXT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return [], {}
    nm = {}
    for n in d.get("nodes") or []:
        h = n.get("h")
        if not h:
            continue
        pn = norm_prov(n.get("region") or "")
        if pn and pn != "未知":
            n = dict(n)
            n["p"] = _PCODE.get(pn, "")
            n["pn"] = pn
        nm[h] = n
    ch = d.get("channels") or []
    _EXT_CACHE.update({"mtime": m, "ch": ch, "nodes": nm})
    return ch, nm


def _safe_days(fs):
    """上线时间可能为空（不知道就别编），空就返回 None。"""
    try:
        return max((date.today() - date.fromisoformat(str(fs)[:10])).days + 1, 1)
    except Exception:
        return None


def allowed_host(url: str) -> bool:
    """只允许中转索引里存在的网关，避免变成公开代理。"""
    try:
        u = urlsplit(url)
    except Exception:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    port = u.port or (443 if u.scheme == "https" else 80)
    key = f"{u.hostname}:{port}"
    if u.hostname in ("127.0.0.1", "localhost", "::1"):  # _OFFTOKEN2 官源内部转发
        return True
    return key in (load_index().get("allowed") or set())


# _SHORTURL 短链播放映射：/p/<hash10> -> 原始线路 URL
_SHORT_PATH = Path("/opt/mcast-api/data/shortmap.json")
_SHORT_LOCK = threading.Lock()
_SHORT = {"m": {}, "dirty": False, "loaded": False, "last": 0.0}

# ---------------- HLS 分片共享缓存 _SEGCACHE ----------------
# 同一分片 6 秒内会被很多人请求，回源一次就够；每人独立回源等于把出口带宽乘以人数。
_SEGCACHE_ON = os.environ.get("MCAST_SEGCACHE", "1") == "1"
_SEG_TTL = float(os.environ.get("MCAST_SEG_TTL", "12"))          # 分片在缓存里留多久（秒）
_SEG_MAX_BYTES = int(os.environ.get("MCAST_SEG_MAX", str(96 * 1024 * 1024)))
_SEG_MAX_ITEMS = int(os.environ.get("MCAST_SEG_ITEMS", "160"))
_SEG_MAX_ITEM = int(os.environ.get("MCAST_SEG_ITEM", str(12 * 1024 * 1024)))
_SEG_CACHE = {}
_SEG_LOCK = threading.Lock()
_SEG_STAT = {"hit": 0, "join": 0, "miss": 0, "saved": 0, "list": 0}


def _seg_want(u: str) -> bool:
    """只对站内中转的 HLS 分片生效；直播长流和播放列表一律不缓存。"""
    if not u:
        return False
    if not any(k in u for k in ("/migu/", "/ysp/", "/mcast/offi/")):
        return False
    p = u.split("?", 1)[0].lower()
    return p.endswith(".ts") or "/seg." in p or "/seg/" in p


def _seg_gc(now):
    """清理过期分片，超容量时按时间淘汰。条目很少，直接重算总字节。"""
    dead = [k for k, v in _SEG_CACHE.items() if v["done"] and now - v["ts"] > _SEG_TTL]
    for k in dead:
        _SEG_CACHE.pop(k, None)
    if len(_SEG_CACHE) <= _SEG_MAX_ITEMS and sum(len(v["body"]) for v in _SEG_CACHE.values()) <= _SEG_MAX_BYTES:
        return
    total = sum(len(v["body"]) for v in _SEG_CACHE.values())
    for _, k in sorted((v["ts"], k) for k, v in _SEG_CACHE.items() if v["done"]):
        if total <= _SEG_MAX_BYTES and len(_SEG_CACHE) <= _SEG_MAX_ITEMS:
            break
        v = _SEG_CACHE.pop(k, None)
        if v:
            total -= len(v["body"])


# ---------------- 直播长流 fan-out _FANOUT ----------------
# 组播频道（/rtp/、/udp/ 裸 TS）是持续长流，没法像 HLS 分片那样"缓存一个完整文件"。
# 但可以"一路回源 + 多客户端分发"：第一个人建立上游连接，数据写进环形缓冲，
# 后面的人从当前写位置跟上同一份字节。容量从"按人数"变成"按同时观看的频道数"。
_FANOUT_ON = os.environ.get("MCAST_FANOUT", "1") == "1"
_FAN_SIZE = int(os.environ.get("MCAST_FAN_SIZE", str(8 * 1024 * 1024)))  # 每路上游环形缓冲
_FAN_IDLE = float(os.environ.get("MCAST_FAN_IDLE", "30"))                # 无人观看后多久关上游
_FAN_MAX = int(os.environ.get("MCAST_FAN_MAX", "120"))                   # 最多同时保留多少路
_FAN_STALL = float(os.environ.get("MCAST_FAN_STALL", "30"))              # 上游多久无数据判定卡死
_FAN = {}
_FAN_LOCK = threading.Lock()
_FAN_STAT = {"create": 0, "join": 0, "gc": 0}
_FAN_GC_TS = [0.0]


def _fan_want(u: str) -> bool:
    """只对直播长流生效。播放列表 / HLS 分片 / 点播文件走原逻辑。"""
    if not u:
        return False
    p = u.split("?", 1)[0].lower()
    if p.endswith((".m3u8", ".m3u", ".mp4", ".mkv")):
        return False
    if _seg_want(u):
        return False
    if "/rtp/" in p or "/udp/" in p:
        return True
    if p.endswith((".ts", ".flv")):
        return True
    return False


class _FanHub:
    """一条上游长流的共享环形缓冲。wpos 是绝对字节偏移，每个客户端各自记 read_pos。"""
    __slots__ = ("key", "buf", "wpos", "cond", "alive", "clients", "ctype", "err", "last", "stop")

    def __init__(self, key):
        self.key = key
        self.buf = bytearray(_FAN_SIZE)
        self.wpos = 0
        self.cond = threading.Condition()
        self.alive = True
        self.clients = 0
        self.ctype = None
        self.err = None
        self.last = time.time()
        self.stop = False


def _fan_pump(hub, target):
    """独立线程拉上游，只负责写入环形缓冲，不直接面向任何客户端。"""
    up = None
    try:
        req = urllib.request.Request(target, headers={"User-Agent": "VLC/3.0", "Accept": "*/*"})
        up = urllib.request.urlopen(req, timeout=10)
        ct = up.headers.get("Content-Type")
        with hub.cond:
            if ct:
                hub.ctype = ct
            hub.cond.notify_all()
        size = _FAN_SIZE
        while not hub.stop:
            chunk = up.read(262144)
            if not chunk:
                break
            n = len(chunk)
            if n >= size:                      # 单次超过缓冲，只保留最后一段
                chunk = chunk[-size:]
                n = size
            with hub.cond:
                i = hub.wpos % size
                end = i + n
                if end <= size:
                    hub.buf[i:end] = chunk
                else:                          # 环形跨界，分两段写
                    k = size - i
                    hub.buf[i:] = chunk[:k]
                    hub.buf[:n - k] = chunk[k:]
                hub.wpos += n
                hub.cond.notify_all()
                # last 只由"观众进出"更新：pump 若每个数据包都刷新它，空闲判定永远为假
                _idle = hub.clients <= 0 and (time.time() - hub.last) > _FAN_IDLE
            if _idle:
                break
    except Exception as ex:  # noqa: BLE001
        with hub.cond:
            hub.err = str(ex)
    finally:
        with hub.cond:
            hub.alive = False
            hub.cond.notify_all()
        try:
            if up:
                up.close()
        except Exception:
            pass
        with _FAN_LOCK:
            if _FAN.get(hub.key) is hub:
                _FAN.pop(hub.key, None)


def _fan_gc(now=None, force=False):
    """回收没有观众的上游。只关连接，不影响正在看的客户端。"""
    now = now or time.time()
    with _FAN_LOCK:
        if not force and now - _FAN_GC_TS[0] < 5:
            return
        _FAN_GC_TS[0] = now
        for k, h in list(_FAN.items()):
            if h.clients <= 0 and (not h.alive or now - h.last > _FAN_IDLE):
                h.stop = True
                with h.cond:
                    h.alive = False
                    h.cond.notify_all()
                _FAN.pop(k, None)
                _FAN_STAT["gc"] += 1


_FAN_GC_STARTED = [False]


def _fan_gc_loop():
    """常驻回收：没人在看就要把上游关掉，否则流会一直空跑占带宽。"""
    while True:
        time.sleep(5)
        try:
            _fan_gc(force=True)
        except Exception:
            pass


def _fan_acquire(target):
    """拿一条流：已有就加入（join），没有就建一条并起上游线程（create）。"""
    _fan_gc()
    if not _FAN_GC_STARTED[0]:
        _FAN_GC_STARTED[0] = True
        threading.Thread(target=_fan_gc_loop, daemon=True).start()
    with _FAN_LOCK:
        h = _FAN.get(target)
        if h is not None and h.alive:
            _FAN_STAT["join"] += 1
            with h.cond:
                h.clients += 1
            return h, False
        if h is not None:
            _FAN.pop(target, None)
        if len(_FAN) >= _FAN_MAX:              # 满了就淘汰最久没人看的一路
            idle = [(v.last, k) for k, v in _FAN.items() if v.clients <= 0]
            if idle:
                vk = min(idle)[1]
                vh = _FAN.pop(vk, None)
                if vh:
                    vh.stop = True
        h = _FanHub(target)
        h.clients = 1
        _FAN[target] = h
        _FAN_STAT["create"] += 1
    threading.Thread(target=_fan_pump, args=(h, target), daemon=True).start()
    return h, True


def _short_load():
    if _SHORT["loaded"]:
        return
    try:
        _SHORT["m"] = json.loads(_SHORT_PATH.read_text(encoding="utf-8")) or {}
        _SHORT["loaded"] = True
    except Exception:
        # 2026-11-26：读失败千万别置 loaded、也别留空 map。
        # 之前就是这里把空 map 坐实，随后 _short_save 把两万多条映射全写没了。
        # 不置 loaded 就能下次重试。
        return


def _short_save():
    now = time.time()
    if not _SHORT["m"]:
        return          # 空 map 绝不写盘，否则一次加载失败就把全部短链抹掉
    if not _SHORT["dirty"] or now - _SHORT["last"] < 10:
        return
    with _SHORT_LOCK:
        if not _SHORT["dirty"] or now - _SHORT["last"] < 10:
            return
        try:
            _SHORT_PATH.parent.mkdir(parents=True, exist_ok=True)
            _SHORT_PATH.write_text(json.dumps(_SHORT["m"], ensure_ascii=False))
            _SHORT["dirty"] = False
            _SHORT["last"] = now
        except Exception:
            pass


def _short_id(url: str) -> str:
    """注册并返回线路短 ID（10 位十六进制，无碰撞注册表）"""
    _short_load()
    h = hashlib.blake2b(url.encode("utf-8"), digest_size=5).hexdigest()
    with _SHORT_LOCK:
        if h not in _SHORT["m"]:
            _SHORT["m"][h] = url
            _SHORT["dirty"] = True
    _short_save()
    return h


def _valid_token(tok: str) -> bool:
    """_SHORTURL 校验订阅 token：存在于用户表且未到期"""
    if not tok:
        return False
    try:
        _ul = json.loads(USERS_FILE.read_text(encoding="utf-8")).get("users") or []
        _me = next((x for x in _ul if x.get("token") == tok), None)
        return bool(_me) and (_me.get("expire") or "") >= datetime.now(BJT).strftime("%Y-%m-%d")
    except Exception:
        return False


# ---------------- _DEVLIMIT 设备数限制：一个订阅最多 N 台设备同时使用 ----------------
# 判定口径：同一 token 在窗口期内出现的不同「公网 IP」算不同设备。
# 同一路由下的多台电视/手机共用一个出口 IP，只算 1 台（宽松，不误伤家庭用户）；
# 把 m3u 转发给别处、由别的网络播放，则会占用名额，超过上限直接 403。
DEV_FILE = Path("/opt/mcast-api/data/devices.json")
DEV_EVENT = Path("/opt/mcast-api/data/dev_events.log")
DEV_LIMIT = max(1, int(os.environ.get("MCAST_DEV_LIMIT", "2") or 2))          # 默认每订阅 2 台
DEV_WINDOW = max(5, int(os.environ.get("MCAST_DEV_WINDOW", "180") or 180))   # 活跃窗口（分钟）
DEV_KEEP_DAYS = 30

_DEV = {"tokens": {}}
_DEV_LOCK = threading.RLock()
_DEV_READY = False
_DEV_DIRTY = False
_DEV_FLUSH_TS = 0.0
_DEV_BG = False

_U_CACHE = {"ts": 0.0, "m": {}}


def _users_map():
    """users.json 3 秒 TTL 缓存：/v/ 每个分片都会查一次，不能次次读盘。"""
    now = time.time()
    with _DEV_LOCK:
        if _U_CACHE["m"] and now - _U_CACHE["ts"] < 3:
            return _U_CACHE["m"]
    try:
        _ul = json.loads(USERS_FILE.read_text(encoding="utf-8")).get("users") or []
    except Exception:
        _ul = []
    _m = {x.get("token"): x for x in _ul if isinstance(x, dict) and x.get("token")}
    with _DEV_LOCK:
        _U_CACHE["m"], _U_CACHE["ts"] = _m, now
    return _m


def _user_rec(tok):
    if not tok:
        return None
    return _users_map().get(tok)


def _dev_state():
    global _DEV_READY
    with _DEV_LOCK:
        if not _DEV_READY:
            try:
                _d = json.loads(DEV_FILE.read_text(encoding="utf-8"))
                if isinstance(_d, dict) and isinstance(_d.get("tokens"), dict):
                    _DEV["tokens"] = _d["tokens"]
            except Exception:
                pass
            _DEV_READY = True
        return _DEV


def _dev_flush(force=False):
    global _DEV_DIRTY, _DEV_FLUSH_TS
    with _DEV_LOCK:
        if not _DEV_DIRTY:
            return
        now = time.time()
        if not force and now - _DEV_FLUSH_TS < 5:
            return
        try:
            DEV_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = DEV_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"tokens": _DEV["tokens"],
                                       "updated": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")},
                                      ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(DEV_FILE)
            _DEV_DIRTY = False
            _DEV_FLUSH_TS = now
        except Exception:
            pass


def _dev_bg():
    """后台每 10 秒落盘一次，避免每个请求都写文件。"""
    global _DEV_BG
    with _DEV_LOCK:
        if _DEV_BG:
            return
        _DEV_BG = True

    def _loop():
        while True:
            time.sleep(10)
            try:
                _dev_flush(True)
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True, name="devlimit-flush").start()


def _client_ip(handler):
    for _h in ("X-Real-IP", "X-Forwarded-For"):
        v = (handler.headers.get(_h) or "").split(",")[0].strip()
        if v:
            return v
    try:
        return handler.client_address[0]
    except Exception:
        return ""


def _ua_short(ua):
    u = (ua or "").lower()
    for k, lab in (("tivimate", "TiviMate"), ("vlc", "VLC"), ("kodi", "Kodi"), ("infuse", "Infuse"),
                   ("potplayer", "PotPlayer"), ("mx player", "MX Player"), ("exoplayer", "ExoPlayer"),
                   ("ijk", "IJKPlayer"), ("lavf", "ffmpeg"), ("okhttp", "okhttp"), ("dalvik", "Android"),
                   ("iphone", "iPhone"), ("ipad", "iPad"), ("appletv", "AppleTV"), ("macintosh", "Mac"),
                   ("windows", "Windows"), ("linux", "Linux"), ("chrome", "Chrome"), ("safari", "Safari"),
                   ("firefox", "Firefox"), ("python", "脚本")):
        if k in u:
            return lab
    return (ua or "未知")[:20] or "未知"


def _dev_event(tok, ip, ua, act, path=""):
    try:
        line = json.dumps({"ts": datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"), "tok": tok,
                           "ip": ip, "ua": _ua_short(ua), "act": act, "path": (path or "")[:160]},
                          ensure_ascii=False)
        with open(DEV_EVENT, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _dev_gate(handler, tok, me=None):
    """_DEVLIMIT 播放闸门。返回 (ok, info)；超出设备数上限时 ok=False。"""
    global _DEV_DIRTY
    now = time.time()
    ip = _client_ip(handler)
    ua = (handler.headers.get("User-Agent") or "")[:160]
    limit = DEV_LIMIT
    try:
        if me and me.get("max_devices"):
            limit = max(1, min(20, int(me["max_devices"])))
    except Exception:
        pass
    if not ip:
        return True, {"ip": "", "used": 0, "limit": limit}
    if ip in ("127.0.0.1", "::1") and not (handler.headers.get("X-Real-IP") or "").strip():
        return True, {"ip": ip, "used": 0, "limit": limit}  # 本机自检/cron 直连不占用户名额
    # 2026-11-28 服务器自身出口 IP：运维 curl 打公网域名自测时会被记成一台设备，
    # 会挤掉用户家里 WiFi 的名额，这里直接放行、不计入绑定表。
    if ip in ("39.108.79.79", "156.233.237.28"):
        return True, {"ip": ip, "used": 0, "limit": limit}
    _dev_bg()
    st = _dev_state()
    with _DEV_LOCK:
        rec = st["tokens"].get(tok)
        if not isinstance(rec, dict):
            rec = {"d": {}}
            st["tokens"][tok] = rec
        devs = rec.get("d")
        if not isinstance(devs, dict):
            devs = rec["d"] = {}
        cut = now - DEV_WINDOW * 60
        for k in [k for k, v in devs.items() if float(v.get("last") or 0) < cut]:
            devs.pop(k, None)
        cur = devs.get(ip)
        if cur is not None:
            cur["last"] = now
            cur["n"] = int(cur.get("n") or 0) + 1
            if ua:
                cur["ua"] = ua
            _DEV_DIRTY = True
            ok, used = True, len(devs)
        elif len(devs) < limit:
            devs[ip] = {"first": now, "last": now, "n": 1, "ua": ua}
            _DEV_DIRTY = True
            ok, used = True, len(devs)
        else:
            rec["block"] = int(rec.get("block") or 0) + 1
            rec["last_block"] = now
            _DEV_DIRTY = True
            ok, used = False, len(devs)
    if ok:
        _dev_flush()
    else:
        _dev_event(tok, ip, ua, "block", getattr(handler, "path", ""))
    return ok, {"ip": ip, "used": used, "limit": limit}


def _dev_reset(tok, ip=""):
    """解绑设备：tok="*" 全部清空；给了 ip 只踢单台。"""
    global _DEV_DIRTY
    with _DEV_LOCK:
        st = _dev_state()
        if tok == "*":
            st["tokens"] = {}
        elif not ip:
            st["tokens"].pop(tok, None)
        else:
            rec = st["tokens"].get(tok)
            if isinstance(rec, dict):
                (rec.get("d") or {}).pop(ip, None)
        _DEV_DIRTY = True
    _dev_flush(True)


def _dev_list(tok):
    """返回该 token 的设备明细（已按最后在线排序）。"""
    now = time.time()
    st = _dev_state()
    with _DEV_LOCK:
        rec = st["tokens"].get(tok) or {}
        devs = dict(rec.get("d") or {})
    out = []
    for ip, v in devs.items():
        out.append({"ip": ip, "ua": v.get("ua") or "", "client": _ua_short(v.get("ua")),
                    "first": int(v.get("first") or 0), "last": int(v.get("last") or 0),
                    "n": int(v.get("n") or 0), "secs": int(now - float(v.get("last") or 0))})
    out.sort(key=lambda x: -x["last"])
    return out


def _dev_limit_of(me):
    try:
        if me and me.get("max_devices"):
            return max(1, min(20, int(me["max_devices"])))
    except Exception:
        pass
    return DEV_LIMIT


def _html_esc(x):
    return (str(x or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _dev_page_html(tok, me, devs, limit):
    now = time.time()
    rows = ""
    for d in devs:
        mins = d["secs"] // 60
        ago = "刚刚" if mins < 1 else (f"{mins} 分钟前" if mins < 60 else f"{mins // 60} 小时前")
        online = d["secs"] <= 15 * 60
        rows += ('<tr><td><span class="dot ' + ("on" if online else "off") + '"></span>' + _html_esc(d["ip"]) +
                 '</td><td>' + _html_esc(d["client"]) + '</td><td>' + ago +
                 '</td><td class="num">' + str(d["n"]) + '</td></tr>')
    if not rows:
        rows = '<tr><td colspan="4" class="empty">最近 ' + str(DEV_WINDOW) + ' 分钟内没有设备在线</td></tr>'
    name = _html_esc((me or {}).get("name") or ("ID " + tok[:6]))
    exp = _html_esc((me or {}).get("expire") or "—")
    host = "39-108-79-79.sslip.io"
    sub = f"https://{host}/mcast/sub/{tok}.m3u"
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>设备管理 · {name}</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;background:#0b0e14;color:#e6e9ef;font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:640px;margin:0 auto;padding:22px 16px 40px}}
h1{{font-size:19px;margin:0 0 4px}}
.sub{{color:#8b93a7;font-size:12.5px;margin-bottom:16px}}
.card{{background:#141924;border:1px solid #222a3a;border-radius:14px;padding:16px;margin-bottom:14px}}
.kv{{display:flex;justify-content:space-between;gap:12px;font-size:13px;padding:4px 0}}
.kv b{{font-weight:600}}
.mut{{color:#8b93a7}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin-top:6px}}
th,td{{text-align:left;padding:8px 6px;border-bottom:1px solid #1e2634}}
th{{color:#8b93a7;font-weight:500;font-size:12px}}
td.num{{text-align:right;font-variant-numeric:tabular-nums}}
tr:last-child td{{border-bottom:0}}
.dot{{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:6px;vertical-align:1px}}
.dot.on{{background:#31d07a;box-shadow:0 0 6px #31d07a}}
.dot.off{{background:#5b6478}}
.empty{{color:#8b93a7;text-align:center;padding:18px 0}}
button{{width:100%;padding:11px;border-radius:11px;border:0;background:#e5484d;color:#fff;font-size:14px;font-weight:600;cursor:pointer}}
button:disabled{{opacity:.5}}
.note{{color:#8b93a7;font-size:12.5px;margin-top:10px;line-height:1.7}}
code{{background:#1b2230;padding:2px 6px;border-radius:6px;font-size:12px;word-break:break-all}}
.ok{{color:#31d07a}}
</style></head><body><div class="wrap">
<h1>设备管理</h1>
<div class="sub">{name} · 有效期至 {exp}</div>
<div class="card">
  <div class="kv"><span class="mut">设备上限</span><b>{limit} 台同时使用</b></div>
  <div class="kv"><span class="mut">当前在线</span><b>{len(devs)} 台</b></div>
  <div class="kv"><span class="mut">统计窗口</span><span class="mut">最近 {DEV_WINDOW} 分钟</span></div>
  <table><thead><tr><th>设备 IP</th><th>客户端</th><th>最后在线</th><th class="num">请求</th></tr></thead>
  <tbody>{rows}</tbody></table>
</div>
<div class="card">
  <button id="btn">解绑全部设备</button>
  <div class="note">换手机、换宽带后如果提示「设备数已满」，点这里解绑，新设备立刻可用；再把下面的订阅地址重新导入即可。</div>
</div>
<div class="card">
  <div class="mut" style="font-size:12.5px;margin-bottom:6px">订阅地址</div>
  <code>{sub}</code>
</div>
<script>
document.getElementById('btn').onclick = function () {{
  var b = this; if (b.disabled) return; b.disabled = true; b.textContent = '解绑中…';
  fetch('/mcast/dev/reset', {{method:'POST', headers:{{'Content-Type':'application/json'}},
    body: JSON.stringify({{t: '{tok}'}})}})
    .then(function (r) {{ return r.json(); }})
    .then(function (d) {{
      if (d && d.ok) {{ b.textContent = '已解绑，请重新导入订阅'; setTimeout(function () {{ location.reload(); }}, 1200); }}
      else {{ b.disabled = false; b.textContent = '解绑失败，稍后再试'; }}
    }})
    .catch(function () {{ b.disabled = false; b.textContent = '解绑失败，请检查网络'; }});
}};
</script>
</div></body></html>"""


def _public_stream(url: str) -> bool:
    """_SUBTOKEN4 目标必须是公网 http(s) 流：拒绝私网/回环/链路本地 IP，防 SSRF"""
    try:
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        h = u.hostname
        import ipaddress as _ipa
        try:
            ip = _ipa.ip_address(h)
        except ValueError:
            return True  # 域名一律放行（token 已是一道门槛）
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
    except Exception:
        return False


def match_region(node: dict, name: str, isp: str) -> bool:
    if name:
        n = name.upper()
        hit = (node.get("p") or "").upper() == n or node.get("pn") == n or (node.get("pn") or "").startswith(n)
        if not hit:
            return False
    if isp and isp not in (node.get("isp") or ""):
        return False
    return True


async def _alive(url: str, timeout: float, sem) -> bool:
    """只发最小请求、读 8KB 判断是否真有流。"""
    async with sem:
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
            writer.write((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                          "User-Agent: VLC/3.0\r\nConnection: close\r\n\r\n").encode())
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            buf = b""
            while len(buf) < 8192:
                chunk = await asyncio.wait_for(reader.read(8192), timeout=timeout)
                if not chunk:
                    break
                buf += chunk
            writer.close()
            return buf.startswith(b"HTTP/1.") and b" 200 " in buf.split(b"\r\n")[0] and len(buf) >= 4096
        except Exception:
            return False


def live_filter(rows: list[dict], sample: int = 2, workers: int = 300, cap: int = 1500) -> list[dict]:
    """两级验流：先每台抽 2 条快速踢掉死网关，再对活网关的所有地址逐条验。

    只抽样不够——同一台网关里频道之间也会各自死；
    只逐条又慢——死网关的几百条全要等超时。两级加起来通常 5~10 秒。
    """
    by_host: dict[str, list[dict]] = {}
    for r in rows:
        by_host.setdefault(r.get("h") or "", []).append(r)

    async def run():
        sem = asyncio.Semaphore(workers)

        async def gate(h):
            res = await asyncio.gather(*(_alive(r.get("u") or "", 2.5, sem) for r in by_host[h][:sample]))
            return h, any(res)

        pairs = await asyncio.gather(*(gate(h) for h in by_host))
        alive = {h for h, ok in pairs if ok}
        keep = [r for r in rows if (r.get("h") or "") in alive][:cap]
        print(f"[live] 抽检通过 {len(alive)}/{len(by_host)} 台，逐条验 {len(keep)} 条", flush=True)

        res = await asyncio.gather(*(_alive(r.get("u") or "", 2.5, sem) for r in keep))
        final = [r for r, ok in zip(keep, res) if ok]
        print(f"[live] 逐条可播 {len(final)}/{len(keep)}", flush=True)
        return final

    return asyncio.run(run())


def build_extract(idx: dict, keyword: str, limit: int) -> dict:
    """复刻 api.809899.xyz/extract_multicast 的响应结构，字段逐一对齐。

        {type, results:[{ip,port,region,channel_count,status,time,type,channels:[{name,url}]}],
         count, timestamp, _debug}
    """
    kw = (keyword or "").strip()
    meta = {n["h"]: n for n in idx.get("nodes") or []}
    buckets: dict[str, list] = {}
    for c in idx.get("channels") or []:
        buckets.setdefault(c["h"], []).append(c)

    out = []
    for h, chans in buckets.items():
        n = meta.get(h, {})
        region = n.get("label") or f'{n.get("pn") or ""} {n.get("isp") or ""}'.strip() or "未知"
        if kw and kw not in region and not any(kw in (c.get("n") or "") for c in chans):
            continue
        host, _, port = h.rpartition(":")
        fs = n.get("fs") or ""
        out.append({
            "ip": host or h,
            "port": int(port) if port.isdigit() else None,
            "region": region,
            "channel_count": str(len(chans)),
            "status": ("暂时失效" if n.get("st") == "暂时失效"
                       else "新上线" if n.get("new")
                       else f"存活{n['days']}天" if n.get("days") and n.get("days") > 1
                       else "正常"),
            "time": (fs[:16].replace("T", " ") if "T" in fs else fs[:16]) if fs else "",
            "type": "multicast",
            "channels": [{"name": c.get("n") or "", "url": c.get("u") or ""} for c in chans],
            "_id": h,
        })

    # 新上线排最前，其余按上线时间倒序
    out.sort(key=lambda x: (0 if x["status"] == "新上线" else 1, x["time"]), reverse=False)
    out.sort(key=lambda x: x["time"], reverse=True)
    out.sort(key=lambda x: 0 if x["status"] == "新上线" else 1)

    picked = out[:limit]
    return {
        "type": "multicast",
        "results": picked,
        "count": len(picked),
        "timestamp": datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"),
        "_debug": {"source": "self-hosted", "loginStatus": "n/a", "cookieFound": False,
                   "pagesFetched": 0, "nodes": len(out), "keyword": kw},
    }


_OFF_CACHE = {"t": 0.0, "host": "", "txt": "", "tok": ""}


def _official_groups(host: str, token: str = "") -> str:  # _OFFTOKEN
    """2026-11-22 咪咕官源/央视官源分组：读 migu.m3u + ysp-live，生成独立链接的 m3u 片段"""
    host = (host or "39-108-79-79.sslip.io").split(":")[0] or "39-108-79-79.sslip.io"
    now = time.time()
    if now - _OFF_CACHE["t"] < 60 and _OFF_CACHE["host"] == host and _OFF_CACHE.get("tok") == (token or ""):
        return _OFF_CACHE["txt"]
    base = f"https://{host}"
    lines = []
    try:
        for _l in Path("/www/wwwroot/live/migu.m3u").read_text(encoding="utf-8").splitlines():
            if _l.startswith("#EXTINF"):
                _m = re.search(r'group-title="[^"]*",(.*)$', _l)
                _nm = (_m.group(1) if _m else "").replace("\u200b", "").strip()
                if _nm:
                    # 2026-11-27 保留 migu.m3u 自带属性，但 tvg-id 要校正成 EPG 的 id
                    # （migu 写的是 CCTV-1，EPG 里是 CCTV1，不改就匹配不到节目单）
                    _e = re.sub(r'group-title="[^"]*"', 'group-title="🎯 咪咕官源"', _l)
                    _e = _e.replace("\u200b", "").strip()
                    if _el:
                        _tid = _el.tvg_id(_nm)
                        if _tid:
                            if 'tvg-id="' in _e:
                                _e = re.sub(r'tvg-id="[^"]*"', 'tvg-id="%s"' % _tid, _e, count=1)
                            else:
                                _e = _e.replace("#EXTINF:-1 ", '#EXTINF:-1 tvg-id="%s" ' % _tid, 1)
                        elif 'tvg-id="' in _e:
                            _old_id = re.search(r'tvg-id="([^"]*)"', _e)
                            # migu 自己编的 id（CHC影迷电影、CGTN西班牙语…）EPG 里没有，
                            # 留着只会让播放器匹配失败，干脆去掉
                            if not _el.has_id(_old_id.group(1) if _old_id else ""):
                                _e = re.sub(r'tvg-id="[^"]*"\s*', '', _e, count=1)
                        _lg = _el.logo_of(_nm)
                        if _lg:
                            if _lg.startswith("/"):
                                _lg = "https://%s%s" % (host, _lg)
                            if 'tvg-logo="' in _e:
                                _e = re.sub(r'tvg-logo="[^"]*"', 'tvg-logo="%s"' % _lg, _e, count=1)
                            else:
                                _e = _e.replace("#EXTINF:-1 ", '#EXTINF:-1 tvg-logo="%s" ' % _lg, 1)
                    lines.append(_e)
            elif _l.startswith("http"):
                _u1 = re.sub(r"^http://39\.108\.79\.79/migu/", base + "/mcast/offi/migu/", _l.strip())
                if token and "?" not in _u1:
                    _u1 += ("?token=" + token)  # _OFFTOKEN2
                lines.append(_u1)
    except Exception:
        pass
    try:
        _t = urllib.request.urlopen("http://127.0.0.1:8766/all.m3u", timeout=5).read().decode("utf-8", "ignore")
        for _l in _t.splitlines():
            if _l.startswith("#EXTINF"):
                _nm = _l.split(",", 1)[-1].strip()
                if _nm:
                    # 2026-11-27 ysp-live 的 all.m3u 不带属性，这里补台标 + EPG
                    _a = (_el.attrs(_nm, host) if _el else "")
                    lines.append(f'#EXTINF:-1 {_a + " " if _a else ""}group-title="📺 央视官源",{_nm}')
            elif _l.startswith("http"):
                _u2 = _l.strip().replace("http://127.0.0.1:8766", base + "/mcast/offi")
                if token and "?" not in _u2:
                    _u2 += ("?token=" + token)  # _OFFTOKEN2
                lines.append(_u2)
    except Exception:
        pass
    _txt = "\n".join(lines)
    _OFF_CACHE.update({"t": now, "host": host, "txt": _txt, "tok": (token or "")})
    return _txt


class Handler(BaseHTTPRequestHandler):
    server_version = "mcast-api/1.0"

    def setup(self):  # _TCPTUNE 2026-11-28
        """关掉 Nagle。直播转发是持续小包流，Nagle 会把小包攒到 40ms 才发，
        表现为起播慢、弱网更卡。TCP_NODELAY 让每个 write 立即出网。"""
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

    def log_message(self, fmt, *args):  # 压掉默认每请求一行
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---------- 响应工具 ----------
    def _send(self, body: bytes, ctype: str, status: int = 200, extra: dict | None = None):
        headers = {}
        if GZIP and "gzip" in (self.headers.get("Accept-Encoding") or "") and len(body) > 1024:
            body = gzip.compress(body, 6)
            headers["Content-Encoding"] = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "X-App-Auth,Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,OPTIONS")
        if ctype.startswith("text/html"):
            self.send_header("Cache-Control", "no-cache, must-revalidate")
        else:
            self.send_header("Cache-Control", "public, max-age=120")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, status: int = 200):
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", status)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "X-App-Auth,Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,OPTIONS")
        self.end_headers()

    do_HEAD = None  # 见下方赋值

    # ---------- 主入口 ----------
    def _redirect(self, url: str):
        """_DIRECT302 token 校验通过后 302 跳转，播放器直连源站，流不耗服务器带宽"""
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

    def _relay(self, target: str, token: str = "", use_cache: bool = True, useproxy: bool = False):  # _SUBTOKEN
        """把网关的 TS 流原样转发给浏览器，并补上 CORS 头（浏览器直连没有 CORS，播不了）。"""
        if use_cache and _SEGCACHE_ON and _seg_want(target):  # _SEGCACHE 分片走共享缓存
            return self._relay_seg(target, token, useproxy)
        if use_cache and _FANOUT_ON and _fan_want(target):    # _FANOUT 长流走一路回源分发
            return self._relay_fanout(target, token)
        try:
            req = urllib.request.Request(target, headers={
                "User-Agent": "VLC/3.0", "Accept": "*/*"})
            up = urllib.request.urlopen(req, timeout=10)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": "upstream_unreachable", "detail": str(e)}, 502)

        ctype = (up.headers.get("Content-Type") or "").lower()
        head = b""
        if "mpegurl" in ctype or target.lower().split("?")[0].endswith(".m3u8"):
            head = up.read(64)
            if head.lstrip().startswith(b"#EXTM3U"):
                body = head + up.read()
                return self._rewrite_playlist(body.decode("utf-8", "ignore"), target, token, useproxy)

        self.send_response(200)
        self.send_header("Content-Type", up.headers.get("Content-Type") or "video/mp2t")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if head:
            try:
                self.wfile.write(head)
            except Exception:
                pass
        try:
            while True:
                chunk = up.read(262144)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            try:
                up.close()
            except Exception:
                pass

    # ---------------- 直播长流 fan-out _FANOUT ----------------
    def _relay_fanout(self, target: str, token: str = ""):
        """长流入口：第一人回源建流，其余人从同一条流跟随，不重复占用出口带宽。"""
        # 2026-11-26 冷启动重连：实测同一个源「第一个请求 504、第二个就正常」——
        # 上游线程偶发连上即 EOF，hub 立刻置 alive=False，观众拿到 504 就是黑屏。
        # 失败时不再直接返回，先把这个坏 hub 摘掉重建一次；两次都失败才报错。
        hub, _ferr = None, None
        for _try in range(2):
            hub, _owner = _fan_acquire(target)
            with hub.cond:
                deadline = time.time() + (12 if _try == 0 else 8)
                while hub.wpos == 0 and hub.alive and time.time() < deadline:
                    hub.cond.wait(0.5)
                if hub.wpos > 0:
                    break
                _ferr = hub.err
                hub.clients -= 1
            hub.stop = True
            with _FAN_LOCK:
                if _FAN.get(target) is hub:
                    _FAN.pop(target, None)
            hub = None
        if hub is None:
            if _ferr:
                return self._json({"error": "upstream_unreachable", "detail": _ferr}, 502)
            return self._json({"error": "upstream_timeout"}, 504)
        try:
            with hub.cond:
                ctype = hub.ctype or "video/mp2t"
                pos = hub.wpos          # 新观众从当前最新处起播，延迟最低；TS 解码器自己找同步头

            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()

            size = _FAN_SIZE
            idle_since = time.time()
            while True:
                with hub.cond:
                    while hub.wpos == pos and hub.alive:
                        hub.cond.wait(2.0)
                        if time.time() - idle_since > _FAN_STALL:
                            return
                    if hub.wpos == pos and not hub.alive:
                        return
                    if hub.wpos - pos > size:          # 观众太慢，积压超缓冲就丢帧追上
                        pos = hub.wpos - (hub.wpos - pos) % 188
                    w = hub.wpos
                    n = min(w - pos, 262144)           # 单次最多 256KB，避免突发卡顿
                    i = pos % size
                    if i + n <= size:
                        data = bytes(hub.buf[i:i + n])
                    else:
                        k = size - i
                        data = bytes(hub.buf[i:]) + bytes(hub.buf[:n - k])
                    pos += n
                idle_since = time.time()
                try:
                    self.wfile.write(data)
                    self.wfile.flush()
                except Exception:
                    return
        finally:
            with hub.cond:
                hub.clients -= 1
                hub.last = time.time()

    # ---------------- HLS 分片共享缓存 _SEGCACHE ----------------
    def _relay_seg(self, target: str, token: str = "", useproxy: bool = False):
        """分片入口：命中直接吐；未命中由第一个请求回源，其余等它下完再吐同一份。"""
        now = time.time()
        ent = None
        owner = False
        with _SEG_LOCK:
            _seg_gc(now)
            cur = _SEG_CACHE.get(target)
            if cur is not None and cur["done"] and not cur.get("err"):
                body = bytes(cur["body"])
                ctype = cur.get("ctype") or "video/mp2t"
                _SEG_STAT["hit"] += 1
                _SEG_STAT["saved"] += len(body)
                return self._send_seg(body, ctype)
            if cur is not None and not cur["done"]:
                ent = cur
                ctype = cur.get("ctype") or "video/mp2t"
            else:
                ent = {"body": bytearray(), "ts": now, "done": False, "err": None,
                       "ctype": None, "cond": threading.Condition(_SEG_LOCK)}
                _SEG_CACHE[target] = ent
                owner = True
                ctype = "video/mp2t"

        if not owner:
            # 先等回源方判断出类型：列表文件必须各自带自己的 token 重写，不能共享字节
            with _SEG_LOCK:
                ent["cond"].wait_for(lambda: ent["done"], timeout=5.0)
                err = ent.get("err")
                got_type = (ent.get("ctype") or "").lower()
                finished = ent["done"]
            if err == "playlist" or "mpegurl" in got_type:
                return self._relay(target, token, use_cache=False, useproxy=useproxy)
            if finished and ent.get("body") and not err:
                body = bytes(ent["body"])
                _SEG_STAT["join"] += 1
                _SEG_STAT["saved"] += len(body)
                return self._send_seg(body, ent.get("ctype") or "video/mp2t")
            # 回源失败或还没好：自己拉，别让用户空等
            return self._relay(target, token, use_cache=False, useproxy=useproxy)
        return self._fetch_seg(ent, target, token, useproxy)

    def _fetch_seg(self, ent, target: str, token: str = "", useproxy: bool = False):
        """第一个请求：回源，一边写自己的 socket 一边喂缓存。"""
        up = None
        try:
            req = urllib.request.Request(target, headers={
                "User-Agent": "VLC/3.0", "Accept": "*/*"})
            up = urllib.request.urlopen(req, timeout=10)
            ctype = (up.headers.get("Content-Type") or "video/mp2t")
            if "mpegurl" in ctype.lower() or target.lower().split("?")[0].endswith(".m3u8"):
                # 播放列表：不缓存，交回原逻辑（带 token 重写）
                with _SEG_LOCK:
                    ent["err"] = "playlist"
                    ent["done"] = True
                    ent["ts"] = time.time()
                    ent["cond"].notify_all()
                    _SEG_CACHE.pop(target, None)
                    _SEG_STAT["list"] += 1
                body = up.read()
                if body.lstrip().startswith(b"#EXTM3U"):
                    return self._rewrite_playlist(body.decode("utf-8", "ignore"), target, token, useproxy)
                return self._json({"error": "bad_playlist"}, 502)
            with _SEG_LOCK:
                ent["ctype"] = ctype
                _SEG_STAT["miss"] += 1
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = up.read(262144)
                if not chunk:
                    break
                with _SEG_LOCK:
                    if ent["err"] is None:
                        if len(ent["body"]) + len(chunk) <= _SEG_MAX_ITEM:
                            ent["body"].extend(chunk)
                        else:
                            ent["err"] = "too_big"   # 超限不缓存，避免直播长流吃内存
                    ent["cond"].notify_all()
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except Exception:
                    break
        except Exception:
            with _SEG_LOCK:
                if ent["err"] is None:
                    ent["err"] = "upstream"
                ent["cond"].notify_all()
        finally:
            try:
                if up:
                    up.close()
            except Exception:
                pass
            with _SEG_LOCK:
                ent["done"] = True
                ent["ts"] = time.time()
                ent["cond"].notify_all()
                if ent["err"]:
                    _SEG_CACHE.pop(target, None)

    def _send_seg(self, body: bytes, ctype: str):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except Exception:
            pass

    def _relay_ffmpeg(self, target: str):
        """用 ffmpeg 重封装一次：多数网关不转发 PMT，浏览器 MSE 拿不到 PAT/PMT 就报错。

        -c copy 不转码，只重建 TS 封装，CPU 开销小。
        """
        try:
            proc = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer",
                 "-i", target, "-c", "copy", "-f", "mpegts", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": "ffmpeg_failed", "detail": str(e)}, 502)

        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            head = proc.stdout.read(188 * 20)
            if head:
                self.wfile.write(head)
                self.wfile.flush()
            while True:
                chunk = proc.stdout.read(262144)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    def _rewrite_playlist(self, text: str, base: str, token: str = "", useproxy: bool = False):  # _SUBTOKEN
        """把 m3u8 里的分片地址也指向 /play，否则浏览器直连分片会被 CORS 挡住。"""
        from urllib.parse import urljoin

        out = []
        for line in text.splitlines():
            t = line.strip()
            if not t or t.startswith("#"):
                out.append(line)
                continue
            absolute = urljoin(base, t)
            _pl = f"/v/{_short_id(absolute)}"  # _SHORTURL
            _q = []
            if token:
                _q.append("t=" + token)
            # 2026-11-28：HLS 源的分片过去丢了 p=1，播放器拿到 /v/xxx?t=xx 会走 302 直连源站，
            # 跨省/跨网拉不动就是卡顿。中转模式下分片必须一并带 p=1 由服务器转发。
            if useproxy:
                _q.append("p=1")
            if _q:
                _pl += "?" + "&".join(_q)
            out.append(_pl)
        body = "\n".join(out).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_POST(self):
        return self.do_GET()

    def do_GET(self):
        method = (self.command or "GET").upper()
        u = urlparse(self.path)
        try:
            _ip = (self.headers.get("X-Real-IP")
                   or (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                   or self.client_address[0])
            if method == "GET" and (u.path.endswith((".html", ".m3u", ".txt", "/")) or u.path == ""):
                visit_hit(_ip, u.path)
        except Exception:
            pass
        if u.path.startswith("/api/") or "extract_multicast" in u.path:
            try:
                ua = (self.headers.get("User-Agent") or "").lower()
                bot = any(k in ua for k in ("python-requests", "curl/", "scrapy",
                                            "spider", "bot", "go-http-client", "java/"))
                kind = "bot" if bot else ("detail" if ("extract_multicast" in u.path or "node=" in u.query) else "list")
                _tick(kind)
            except Exception:
                pass
        path = u.path.rstrip("/") or "/"
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}

        if APP_TOKEN and (path.startswith("/api/") or path.endswith("/extract_multicast")):
            if path != "/api/authtoken":  # _LISTAUTH 子请求走本机、不带头
                got = self.headers.get("X-App-Auth") or qs.get("token") or ""
                if got != APP_TOKEN:
                    return self._json({"error": "unauthorized"}, 401)
            elif self.client_address[0] not in ("127.0.0.1", "::1"):
                return self._json({"error": "unauthorized"}, 401)

        try:
            idx = load_index()
        except Exception as e:  # noqa: BLE001
            return self._json({"error": "index_unavailable", "detail": str(e)}, 503)

        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            _rl = rel.lower()  # _DATASTOP 站点数据目录：地址表与订阅不允许直链下载
            _blocked = (
                (_rl.startswith("tv/data/public/")
                 and (_rl.endswith((".m3u", ".m3u8", ".txt"))
                      or _rl.startswith("tv/data/public/urls/")
                      or _rl.startswith("tv/data/public/sub/")))
                or _rl.startswith("sub/")
                or _rl.endswith((".m3u", ".m3u8"))
                or _rl == "tpl.txt"
            )  # _DATASTOP3 地址表/订阅/模板一律不可直链
            if _blocked:
                return self._json({"error": "forbidden"}, 403)
            f = (STATIC_DIR / rel).resolve()
            if STATIC_DIR.resolve() in f.parents:
                if f.is_dir():
                    idx = f / "index.html"
                    if idx.is_file():
                        return self._send(idx.read_bytes(), "text/html; charset=utf-8")
                elif f.is_file():
                    return self._send(f.read_bytes(),
                                      CTYPES.get(f.suffix, "application/octet-stream"))
            return self._json({"error": "not_found"}, 404)

        if path == "/" and APP_PATH.exists():  # _HOMETV 根路径→会员站首页
            return self._redirect("/mcast/static/tv/index.html")
        if path in ("/list", "/site") and APP_PATH.exists():  # _LISTAUTH 运维页需后台登录
            _lsid = ""
            _lsids = []
            for _part in (self.headers.get("Cookie") or "").split(";"):
                _k, _, _v = _part.strip().partition("=")
                if _k == "mcadmin":
                    _lsids.append(_v.strip())
            for _s in reversed(_lsids):
                if _ADMIN_SESS.get(_s, 0) >= time.time():
                    _lsid = _s
                    break
            if (not _lsid or _ADMIN_SESS.get(_lsid, 0) < time.time()) and not _ticket_ok(qs, "/mcast/list"):
                if "text/html" in (self.headers.get("Accept") or ""):
                    # _LISTSIGNIN 浏览器直接打开时原地给登录框，登录后拿票据回到本页，地址栏不变
                    return self._send(_LIST_LOGIN_HTML.encode(), "text/html; charset=utf-8")
                try:
                    print("[LISTDIAG] mcadmin=%d sid=%s ua=%s ticket=%s" % (
                        len(_lsids), (_lsid or "-")[:8],
                        (self.headers.get("User-Agent") or "")[:26], (qs.get("k") or "-")[:6]), flush=True)
                except Exception:
                    pass
                return self._redirect("/mcast/static/tv/admin.html?next=%2Fmcast%2Flist")
            _lh = APP_PATH.read_text(encoding="utf-8")
            _inject = ("<script>window.__MCAUTH=" + json.dumps(APP_TOKEN) + ";"
                       "(function(){var f=window.fetch;window.fetch=function(u,o){o=o||{};"
                       "var s=typeof u==='string'?u:(u&&u.url)||'';"
                       "if(s.indexOf('/mcast/api/')>=0){var h=Object.assign({},o.headers||{},"
                       "{'X-App-Auth':window.__MCAUTH});o.headers=h;}return f(u,o);};})();</script>")
            _lh = _lh.replace("</head>", _inject + "</head>", 1)
            return self._send(_lh.encode(), "text/html; charset=utf-8")

        if path in ("/evidence", "/evid") and Path("/opt/mcast-api/evidence.html").exists():
            # _EVIDENCE 验流证据链独立页：与源仓库页一样要求后台登录
            _esid = ""
            _esids = []
            for _part in (self.headers.get("Cookie") or "").split(";"):
                _k, _, _v = _part.strip().partition("=")
                if _k == "mcadmin":
                    _esids.append(_v.strip())
            for _s in reversed(_esids):
                if _ADMIN_SESS.get(_s, 0) >= time.time():
                    _esid = _s
                    break
            if not _esid or _ADMIN_SESS.get(_esid, 0) < time.time():
                return self._redirect("/mcast/static/tv/admin.html")
            return self._send(Path("/opt/mcast-api/evidence.html").read_bytes(),
                              "text/html; charset=utf-8")

        if path == "/legacy" and SITE_PATH.exists():
            return self._send(SITE_PATH.read_bytes(), "text/html; charset=utf-8")

        if path.startswith("/offi/"):  # _OFFTOKEN2 官源代理：token 有效期校验
            _tok = ""
            for _k, _v in qs.items():
                if _k in ("token", "t"):  # _SHORTURL 兼容短参数名
                    _tok = _v[-1] if isinstance(_v, list) else _v
                    break
            _me = _user_rec(_tok)
            _ok = bool(_me) and (_me.get("expire") or "") >= datetime.now(BJT).strftime("%Y-%m-%d")
            if not _ok:
                return self._json({"error": "invalid_or_expired_token"}, 403)
            _dok, _dinf = _dev_gate(self, _tok, _me)  # _DEVLIMIT
            if not _dok:
                return self._json({"error": "device_limit_reached", "limit": _dinf.get("limit"),
                                   "message": "该订阅已在 " + str(_dinf.get("limit")) + " 台设备上使用，请先在其它设备退出播放"}, 403)
            _sub = path[len("/offi/"):]
            if _sub.startswith("migu/"):
                _target = "http://127.0.0.1:8093/migu/" + _sub[len("migu/"):]
            elif _sub.startswith("ysp/"):
                _target = "http://127.0.0.1:8766/" + _sub[len("ysp/"):]
            else:
                return self._json({"error": "not_found"}, 404)
            return self._relay(_target, _tok)  # _SUBTOKEN

        if path.startswith("/v/"):  # _SHORTURL 短链播放：/v/<短ID>?t=<token>
            # 2026-11-26 修：_short_load() 原本只在 _short_id() 里调用，/v/ 这条路径没调，
            # 于是服务一重启、又没人打开过列表页时，内存 map 是空的，
            # 所有短链都返回 404 not_found，整份订阅全播不了。
            _short_load()
            _sid = path[3:].strip()
            _starget = _SHORT.get("m", {}).get(_sid)
            if not _starget:
                return self._json({"error": "not_found"}, 404)
            _stok, _pforce = "", ""
            for _k, _v in qs.items():
                if _k in ("t", "token"):
                    _stok = _v[-1] if isinstance(_v, list) else _v
                elif _k in ("p", "proxy"):
                    _pforce = _v[-1] if isinstance(_v, list) else _v
            _vme = _user_rec(_stok)
            if not (bool(_vme) and (_vme.get("expire") or "") >= datetime.now(BJT).strftime("%Y-%m-%d")):
                return self._json({"error": "invalid_or_expired_token"}, 403)
            _dok, _dinf = _dev_gate(self, _stok, _vme)  # _DEVLIMIT
            if not _dok:
                return self._json({"error": "device_limit_reached", "limit": _dinf.get("limit"),
                                   "used": _dinf.get("used"),
                                   "message": "该订阅已在 " + str(_dinf.get("limit")) + " 台设备上使用，请先在其它设备退出播放"}, 403)
            # _DIRECT302 中转(p=1)与官源/内网地址经服务器转发；直连公网线路 302 不耗服务器流量
            if _pforce == "1" or _starget.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]")):
                return self._relay(_starget, _stok, useproxy=(_pforce == "1"))
            return self._redirect(_starget)

        if path == "/play":
            target = qs.get("u") or ""
            if not target:
                return self._json({"error": "host_not_allowed"}, 403)
            _ptok = ""
            for _k, _v in qs.items():
                if _k == "token":
                    _ptok = _v[-1] if isinstance(_v, list) else _v
                    break
            _pme = _user_rec(_ptok)
            _pok = bool(_pme) and (_pme.get("expire") or "") >= datetime.now(BJT).strftime("%Y-%m-%d")
            if not _pok:  # _SUBTOKEN 播放代理强制校验有效期 token
                return self._json({"error": "invalid_or_expired_token"}, 403)
            _dok, _dinf = _dev_gate(self, _ptok, _pme)  # _DEVLIMIT
            if not _dok:
                return self._json({"error": "device_limit_reached", "limit": _dinf.get("limit"),
                                   "used": _dinf.get("used"),
                                   "message": "该订阅已在 " + str(_dinf.get("limit")) + " 台设备上使用，请先在其它设备退出播放"}, 403)
            if not allowed_host(target) and not _public_stream(target):  # _SUBTOKEN4 有效token放行公网流
                return self._json({"error": "host_not_allowed"}, 403)
            if qs.get("remux") == "1":
                return self._relay_ffmpeg(target)
            return self._relay(target, _ptok)

        # ---------------- 付费订阅订单 _PAYORDER（支付宝扫码 + 人工审核） ----------------
        if path in ("/pay/qr_create", "/mcast/pay/qr_create") and method == "POST":  # _PAYRECV 唯一金额下单
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except Exception:
                body = {}
            _tier = str(body.get("tier") or "").strip()
            _TIERS = {"m1": (8, 30, "一个月"), "m3": (20, 90, "三个月"),
                      "m6": (40, 180, "六个月"), "m12": (80, 365, "十二个月")}
            if _tier not in _TIERS:
                return self._json({"ok": False, "error": "bad_tier"}, 400)
            _amt, _days, _lab = _TIERS[_tier]
            _phone = str(body.get("phone") or "").strip()
            if not (len(_phone) == 11 and _phone.isdigit() and _phone.startswith("1")):
                return self._json({"ok": False, "error": "bad_phone"}, 400)
            _ip = self.headers.get("X-Real-IP") or (self.client_address[0] if self.client_address else "")
            _now = datetime.now(BJT)
            _now_ts = int(time.time())
            with open("/opt/mcast-api/data/pay_lock", "a") as _lk:
                fcntl.flock(_lk, fcntl.LOCK_EX)
                try:
                    try:
                        _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
                    except Exception:
                        _od = {"orders": []}
                    # 同一手机号重复下单：旧未支付单自动作废，避免自己占自己的金额
                    for _o in _od.get("orders") or []:
                        if (_o.get("status") in ("waitpay", "pending")
                                and (_o.get("phone") or "") == _phone):
                            _o["status"] = "expired"
                            _o["closed"] = "重复下单自动关闭"
                    _used = set()
                    for _o in _od.get("orders") or []:
                        _st = _o.get("status")
                        if not _o.get("amount_f"):
                            continue
                        _age = _now_ts - int(_o.get("ts") or 0)
                        if _st in ("waitpay", "pending") and _age < 1200:
                            _used.add(round(float(_o["amount_f"]), 2))
                        elif (_st in ("rejected", "expired") and _age < 300
                                and (_o.get("phone") or "") != _phone):
                            _used.add(round(float(_o["amount_f"]), 2))
                    _val = None
                    for _i in range(0, 100):  # _INTFIRST 默认整数，冲突才加零头
                        _c = round(_amt + _i / 100.0, 2)
                        if _c not in _used:
                            _val = _c
                            break
                    if _val is None:
                        return self._json({"ok": False, "error": "busy"}, 429)
                    _tok = hashlib.sha256(os.urandom(12)).hexdigest()[:12]
                    _oid = _now.strftime("%Y%m%d%H%M%S") + _tok[-4:]
                    _od.setdefault("orders", []).append({
                        "id": _oid, "tier": _tier, "label": _lab, "amount": _amt,
                        "amount_f": _val, "days": _days, "status": "waitpay",
                        "created": _now.strftime("%Y-%m-%d %H:%M"), "ts": _now_ts,
                        "ip": _ip, "phone": _phone, "auto": 1})
                    ORDERS_FILE.write_text(json.dumps({"orders": _od["orders"],
                                                       "updated": _now.strftime("%Y-%m-%d %H:%M")},
                                                      ensure_ascii=False, indent=1), encoding="utf-8")
                finally:
                    fcntl.flock(_lk, fcntl.LOCK_UN)
            return self._json({"ok": True, "mode": "qr", "order_id": _oid,
                               "amount": _val, "base": _amt, "label": _lab,
                               "qr": "",
                               "pay_url": "",
                               "mon": _monitor_online(),  # _MONFLAG 监控端是否在线
                               "expire": 600})

        if path in ("/pay/qr_check", "/mcast/pay/qr_check"):  # _PAYRECV 到账检测→自动开通
            _qs = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            _oid = str(_qs.get("id") or "")
            if not _oid:
                return self._json({"ok": False, "error": "bad_id"}, 400)
            try:
                _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
            except Exception:
                _od = {"orders": []}
            _o = next((x for x in _od.get("orders") or [] if x.get("id") == _oid), None)
            if not _o:
                return self._json({"ok": False, "error": "not_found"}, 404)
            _tk0 = _o.get("token") or ""
            if _o.get("status") == "paid" and _tk0:
                return self._json({"ok": True, "status": "paid", "order_id": _oid,
                                   "expire": _o.get("expire", ""),
                                   "url": "/mcast/sub/" + _tk0 + ".m3u",
                                   "proxy_url": "/mcast/sub/" + _tk0 + ".m3u?proxy=1"})
            _now_ts2 = int(time.time())
            if _now_ts2 - int(_o.get("ts") or 0) > 900:
                if _o.get("status") == "waitpay":
                    _o["status"] = "expired"
                    try:
                        ORDERS_FILE.write_text(json.dumps({"orders": _od["orders"],
                                                           "updated": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")},
                                                          ensure_ascii=False, indent=1), encoding="utf-8")
                    except Exception:
                        pass
                return self._json({"ok": True, "status": "expired", "order_id": _oid})
            _hits_path = Path("/opt/mcast-api/data/pay_hits.json")
            _hit = None
            with open("/opt/mcast-api/data/pay_hits.lock", "a") as _lk:
                fcntl.flock(_lk, fcntl.LOCK_EX)
                try:
                    try:
                        _hd = json.loads(_hits_path.read_text(encoding="utf-8"))
                    except Exception:
                        _hd = {"hits": []}
                    _want = round(float(_o.get("amount_f") or 0), 2)
                    for _h in _hd.get("hits") or []:
                        if _h.get("used_by"):
                            continue
                        if abs(float(_h.get("price") or 0) - _want) < 0.005 and int(_h.get("ts") or 0) >= int(_o.get("ts") or 0) - 120:
                            _h["used_by"] = _oid
                            _hit = _h
                            break
                    if _hit:
                        _hits_path.write_text(json.dumps(_hd, ensure_ascii=False, indent=1), encoding="utf-8")
                finally:
                    fcntl.flock(_lk, fcntl.LOCK_UN)
            if not _hit:
                return self._json({"ok": True, "status": "waiting", "order_id": _oid})
            _now2 = datetime.now(BJT)
            _exp2 = (_now2 + timedelta(days=int(_o.get("days") or 30))).strftime("%Y-%m-%d")
            _newtok = hashlib.sha256(os.urandom(12)).hexdigest()[:12]
            try:
                _d2 = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            except Exception:
                _d2 = {"users": []}
            _d2.setdefault("users", []).append({"name": "VIP" + _oid[-4:], "token": _newtok,
                                                "expire": _exp2,
                                                "created": _now2.strftime("%Y-%m-%d %H:%M"),
                                                "hits": 0, "phone": _o.get("phone", "")})
            USERS_FILE.write_text(json.dumps({"users": _d2["users"],
                                              "updated": _now2.strftime("%Y-%m-%d %H:%M")},
                                             ensure_ascii=False, indent=1), encoding="utf-8")
            _o["status"] = "paid"
            _o["token"] = _newtok
            _o["expire"] = _exp2
            _o["approved"] = _now2.strftime("%Y-%m-%d %H:%M") + "（自动）"
            _o["hit_price"] = _hit.get("price")
            ORDERS_FILE.write_text(json.dumps({"orders": _od["orders"],
                                               "updated": _now2.strftime("%Y-%m-%d %H:%M")},
                                              ensure_ascii=False, indent=1), encoding="utf-8")
            return self._json({"ok": True, "status": "paid", "order_id": _oid, "expire": _exp2,
                               "url": "/mcast/sub/" + _newtok + ".m3u",
                               "proxy_url": "/mcast/sub/" + _newtok + ".m3u?proxy=1"})

        if path in ("/pay/order_create", "/mcast/pay/order_create") and method == "POST":
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except Exception:
                body = {}
            tier = str(body.get("tier") or "").strip()
            _TIERS = {"trial": (0, 1, "免费试用"), "m1": (8, 30, "一个月"),
                      "m3": (20, 90, "三个月"), "m6": (40, 180, "六个月"), "m12": (80, 365, "十二个月")}
            if tier not in _TIERS:
                return self._json({"ok": False, "error": "bad_tier"}, 400)
            _amt, _days, _lab = _TIERS[tier]
            _phone = str(body.get("phone") or "").strip()
            if not (len(_phone) == 11 and _phone.isdigit() and _phone.startswith("1")):  # _PAYPHONE
                return self._json({"ok": False, "error": "bad_phone"}, 400)
            _tok = hashlib.sha256(os.urandom(12)).hexdigest()[:12]
            _now = datetime.now(BJT)
            if tier == "trial":
                _exp = (_now + timedelta(days=1)).strftime("%Y-%m-%d")
                try:
                    _d = json.loads(USERS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    _d = {"users": []}
                # _TRIALONCE 一个手机号只能领一次免费试用（试用号到期被清理后仍记着）
                _tp_file = Path("/opt/mcast-api/data/trial_phones.json")
                try:
                    _tp = json.loads(_tp_file.read_text(encoding="utf-8"))
                    if not isinstance(_tp, dict):
                        _tp = {}
                except Exception:
                    _tp = {}
                _phones = _tp.setdefault("phones", {})
                for _u0 in _d.get("users") or []:
                    if (str(_u0.get("name") or "").startswith("试用")
                            and (_u0.get("phone") or "")):
                        _ph0 = _u0["phone"]
                        _cr0 = str(_u0.get("created") or "")
                        if _cr0 > str(_phones.get(_ph0) or ""):  # 取最近一次领取时间
                            _phones[_ph0] = _cr0
                _today = _now.strftime("%Y-%m-%d")
                _last = str(_phones.get(_phone) or "")[:10]
                if _last == _today:   # _TRIALDAY 一个手机号一天只能领一次
                    return self._json({"ok": False, "error": "trial_today",
                                       "msg": "该手机号今天已领过免费试用，明天可再领；需要连续使用请选择付费套餐"}, 200)
                _d.setdefault("users", []).append({"name": "试用" + _tok[-4:], "token": _tok,
                                                   "expire": _exp,
                                                   "created": _now.strftime("%Y-%m-%d %H:%M"), "hits": 0, "phone": _phone})  # _PAYPHONE
                USERS_FILE.write_text(json.dumps({"users": _d["users"],
                                                  "updated": _now.strftime("%Y-%m-%d %H:%M")},
                                                 ensure_ascii=False, indent=1), encoding="utf-8")
                try:
                    _phones[_phone] = _now.strftime("%Y-%m-%d")
                    _tp_file.parent.mkdir(parents=True, exist_ok=True)
                    _tp_file.write_text(json.dumps(_tp, ensure_ascii=False, indent=1), encoding="utf-8")
                except Exception:
                    pass
                return self._json({"ok": True, "mode": "trial", "token": _tok, "expire": _exp,
                                   "url": f"/mcast/sub/{_tok}.m3u",
                                   "proxy_url": f"/mcast/sub/{_tok}.m3u?proxy=1"})
            _oid = _now.strftime("%Y%m%d%H%M%S") + _tok[-4:]
            try:
                _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
            except Exception:
                _od = {"orders": []}
            _od.setdefault("orders", []).append({
                "id": _oid, "tier": tier, "label": _lab, "amount": _amt, "days": _days,
                "status": "pending", "created": _now.strftime("%Y-%m-%d %H:%M"), "ip": _ip, "phone": _phone})  # _PAYAUTO _PAYPHONE
            ORDERS_FILE.write_text(json.dumps({"orders": _od["orders"],
                                               "updated": _now.strftime("%Y-%m-%d %H:%M")},
                                              ensure_ascii=False, indent=1), encoding="utf-8")
            return self._json({"ok": True, "mode": "paid", "order_id": _oid,
                               "amount": _amt, "label": _lab,
                               "pay_url": ""})


        if path in ("/pay/order_query", "/mcast/pay/order_query"):
            _oid = (qs.get("id") or "").strip()
            if not _oid:
                return self._json({"ok": False, "error": "need_id"}, 400)
            try:
                _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
            except Exception:
                _od = {"orders": []}
            for _o in _od.get("orders") or []:
                if _o.get("id") == _oid:
                    _r = {"ok": True, "id": _oid, "status": _o.get("status"),
                          "label": _o.get("label"), "amount": _o.get("amount"),
                          "created": _o.get("created")}
                    if _o.get("status") == "paid":
                        _r.update({"token": _o.get("token"), "expire": _o.get("expire"),
                                   "url": f"/mcast/sub/{_o.get('token')}.m3u",
                                   "proxy_url": f"/mcast/sub/{_o.get('token')}.m3u?proxy=1"})
                    return self._json(_r)
            return self._json({"ok": False, "error": "not_found"}, 404)

        if path in ("/pay/order_byphone", "/mcast/pay/order_byphone"):  # _PAYPHONE 手机号找回
            _ph = (qs.get("phone") or "").strip()
            if not (len(_ph) == 11 and _ph.isdigit() and _ph.startswith("1")):
                return self._json({"ok": False, "error": "bad_phone"}, 400)
            _mine = []
            try:
                _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
            except Exception:
                _od = {"orders": []}
            for _o in reversed(_od.get("orders") or []):
                if _o.get("phone") != _ph:
                    continue
                _r = {"id": _o.get("id"), "status": _o.get("status"),
                      "label": _o.get("label"), "amount": _o.get("amount"),
                      "created": _o.get("created")}
                if _o.get("status") == "paid":
                    _r.update({"token": _o.get("token"), "expire": _o.get("expire"),
                               "url": f"/mcast/sub/{_o.get('token')}.m3u",
                               "proxy_url": f"/mcast/sub/{_o.get('token')}.m3u?proxy=1"})
                _mine.append(_r)
                if len(_mine) >= 10:
                    break
            try:
                _ud = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            except Exception:
                _ud = {"users": []}
            for _u in reversed(_ud.get("users") or []):
                if _u.get("phone") != _ph or not str(_u.get("name", "")).startswith("试用"):
                    continue
                _mine.append({"id": "-", "status": "paid", "label": "免费试用", "amount": 0,
                              "created": _u.get("created"), "token": _u.get("token"),
                              "expire": _u.get("expire"),
                              "url": f"/mcast/sub/{_u.get('token')}.m3u",
                              "proxy_url": f"/mcast/sub/{_u.get('token')}.m3u?proxy=1"})
                if len(_mine) >= 10:
                    break
            return self._json({"ok": True, "phone": _ph, "orders": _mine})

        if path in ("/pay/myorders", "/mcast/pay/myorders"):  # _PAYFIND 按IP找回订单
            _cip = (self.headers.get("X-Real-IP")
                    or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                    or self.client_address[0])
            try:
                _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
            except Exception:
                _od = {"orders": []}
            _mine = []
            for _o in reversed(_od.get("orders") or []):
                if _o.get("ip") != _cip:
                    continue
                _r = {"id": _o.get("id"), "status": _o.get("status"),
                      "label": _o.get("label"), "amount": _o.get("amount"),
                      "created": _o.get("created")}
                if _o.get("status") == "paid":
                    _r.update({"token": _o.get("token"), "expire": _o.get("expire"),
                               "url": f"/mcast/sub/{_o.get('token')}.m3u",
                               "proxy_url": f"/mcast/sub/{_o.get('token')}.m3u?proxy=1"})
                _mine.append(_r)
                if len(_mine) >= 10:
                    break
            return self._json({"ok": True, "ip": _cip, "orders": _mine})

        if path in ("/dev", "/dev/"):  # _DEVLIMIT 用户自助查设备 / 解绑
            _dtok = ""
            for _k, _v in qs.items():
                if _k in ("t", "token"):
                    _dtok = _v[-1] if isinstance(_v, list) else _v
                    break
            _dme = _user_rec(_dtok)
            if not _dme:
                return self._send("<meta charset=utf-8><p style='font-family:sans-serif;padding:24px'>"
                                  "链接无效或订阅已到期，请回到会员中心重新获取。</p>".encode("utf-8"),
                                  "text/html; charset=utf-8", 404)
            return self._send(_dev_page_html(_dtok, _dme, _dev_list(_dtok),
                                             _dev_limit_of(_dme)).encode("utf-8"),
                              "text/html; charset=utf-8")

        if path in ("/dev/reset", "/dev/unbind") and method == "POST":
            try:
                _b = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except Exception:
                _b = {}
            _t = str(_b.get("t") or _b.get("token") or "").strip()
            if not _t or not _user_rec(_t):
                return self._json({"ok": False, "error": "invalid_token"}, 403)
            _dev_reset(_t)
            _dev_event(_t, _client_ip(self), self.headers.get("User-Agent") or "", "reset", "/dev/reset")
            return self._json({"ok": True})

        if path == "/doc" and DOC_PATH.exists():
            return self._send(DOC_PATH.read_bytes(), "text/html; charset=utf-8")

        if path == "/favicon.ico":
            return self._send(b"", "image/x-icon", 204)

        if path == "/":
            return self._send(
                ("组播源查询接口\n\n"
                 "GET /api/health\n"
                 "GET /api/regions\n"
                 "GET /api/nodes?region=CQ\n"
                 "GET /api/multicast?region=CQ&q=CCTV&format=m3u&limit=500\n").encode(),
                "text/plain; charset=utf-8")

        if path in ("/admin", "/admin/") and (Path("/opt/mcast-api/admin.html")).exists():
            return self._send(Path("/opt/mcast-api/admin.html").read_bytes(), "text/html; charset=utf-8")

        if path == "/admin/api/login" and method == "POST":
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except Exception:
                return self._json({"ok": False}, 400)
            if str(body.get("password") or "") != admin_password():
                return self._json({"ok": False, "error": "密码错误"}, 403)
            sid = hashlib.sha256(os.urandom(16)).hexdigest()[:32]
            _ADMIN_SESS[sid] = time.time() + 7 * 86400
            _sess_save()
            self.send_response(200)
            self.send_header("Set-Cookie", f"mcadmin={sid}; Path=/; Max-Age=604800; SameSite=Lax")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            body_b = json.dumps({"ok": True}).encode()
            self.send_header("Content-Length", str(len(body_b)))
            self.end_headers()
            self.wfile.write(body_b)
            return

        if path.startswith("/admin/api/"):
            # _MULTICK 浏览器可能残留多个同名 mcadmin（不同 Path），逐个试，取有效的那个
            sid = ""
            _allsid = []
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "mcadmin":
                    _allsid.append(v.strip())
            for _s in reversed(_allsid):
                if _ADMIN_SESS.get(_s, 0) >= time.time():
                    sid = _s
                    break
            if not sid or _ADMIN_SESS.get(sid, 0) < time.time():
                try:
                    print("[AUTHDIAG] %s mc_count=%d in_sess=%s ua=%s" % (
                        path, len(_allsid), (sid in _ADMIN_SESS) if sid else False,
                        (self.headers.get("User-Agent") or "")[:26]), flush=True)
                except Exception:
                    pass
                return self._json({"ok": False, "error": "unauthorized"}, 401)

            if path == "/admin/api/listticket":  # _LISTTICK 给源仓库/证据页签发票据
                _to = qs.get("to") or "/mcast/list"
                if _to not in ("/mcast/list", "/mcast/evidence"):
                    _to = "/mcast/list"
                return self._json({"ok": True, "k": _ticket_issue(_to), "to": _to})

            if path == "/admin/api/evidence":  # _EVIDENCE 验流证据链（频道→线路的可核查记录）
                try:
                    sys.path.insert(0, "/opt/mcast-api")
                    import evidence as _evd
                    return self._json(_evd.build(qs))
                except Exception as _e:  # noqa: BLE001
                    return self._json({"ok": False,
                                       "error": "%s: %s" % (type(_e).__name__, _e)}, 500)

            if path == "/admin/api/groups":  # _GRPSUB 可用分组清单
                try:
                    _root = Path("/opt/mcast-api/static/tv/data/public/sub")
                    _ds = sorted([d for d in _root.iterdir() if d.is_dir()], key=lambda d: d.name)
                    _tx = (_ds[-1] / "all.m3u").read_text(encoding="utf-8") if _ds else ""
                except Exception:
                    _tx = ""
                _gl = [{"name": k, "count": v} for k, v in _m3u_groups(_tx)]
                try:  # _OFFIGRP 官源分组也列进清单，否则勾选白名单的会员会被过滤掉
                    _have = set(x["name"] for x in _gl)
                    for _k, _v in _m3u_groups(_official_groups("39-108-79-79.sslip.io", "")):
                        if _k not in _have:
                            _gl.append({"name": _k, "count": _v})
                except Exception:
                    pass
                return self._json({"ok": True, "groups": _gl})

            if path == "/admin/api/status":
                try:
                    idx = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
                except Exception:
                    idx = {"nodes": [], "channels": []}
                nodes = idx.get("nodes") or []
                try:
                    st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                except Exception:
                    st = {}
                ok_hosts = sum(1 for v in st.values()
                               if v.get("last_ok") and v.get("fails", 0) < 3)
                try:
                    ext = json.loads(EXT_PATH.read_text(encoding="utf-8"))
                except Exception:
                    ext = {}
                try:
                    runs = json.loads(Path("/opt/mcast-api/data/quake_usage.json").read_text(encoding="utf-8"))
                except Exception:
                    runs = {}
                return self._json({
                    "ok": True,
                    "stats": {"nodes": len(nodes), "channels": len({c.get("n") for c in idx.get("channels") or []}),
                              "streams": len(idx.get("channels") or []), "ok_hosts": ok_hosts},
                    "ext": {"nodes": len(ext.get("nodes") or []), "streams": len(ext.get("channels") or []),
                            "updated": ext.get("updated") or ""},
                    "quake": runs,
                    "jobs": sorted([{"id": j["id"], "label": j["label"], "status": j["status"],
                                     "secs": round(time.time() - j["start"])}
                                    for j in _JOBS.values()], key=lambda x: x["id"])[-6:],
                    "generated_at": idx.get("generated_at") or "",
                })

            if path == "/admin/api/run" and method == "POST":
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except Exception:
                    body = {}
                name = str(body.get("name") or "")
                if name not in JOB_DEFS:
                    return self._json({"ok": False, "error": "unknown"}, 400)
                running = [j for j in _JOBS.values() if j["status"] == "running"]
                if running:
                    return self._json({"ok": False, "error": "已有任务在跑：" + running[0]["label"]}, 429)
                return self._json({"ok": True, "job": run_job(name)})

            if path == "/admin/api/job":
                jid = (qs.get("id") or [""])[0]
                j = _JOBS.get(jid)
                if not j:
                    return self._json({"ok": False, "error": "not_found"}, 404)
                return self._json({"ok": True, "job": {"id": j["id"], "status": j["status"],
                                                       "label": j["label"], "out": j["out"]}})

            if path == "/admin/api/users" and method == "GET":
                _purge_expired_trials()  # _TRIALPURGE 拉列表前先清到期试用号
                try:
                    d = json.loads(USERS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    d = {"users": []}
                rows = d.get("users") or []
                today = datetime.now(BJT).strftime("%Y-%m-%d")
                act = sum(1 for x in rows if (x.get("expire") or "") >= today)
                _nowts = time.time()
                for _x in rows:  # _DEVLIMIT 带上设备数，后台表格直接显示
                    _rec = (_dev_state().get("tokens") or {}).get(_x.get("token")) or {}
                    _dv = _rec.get("d") or {}
                    _live = sum(1 for _v in _dv.values()
                                if _nowts - float(_v.get("last") or 0) <= DEV_WINDOW * 60)
                    _x["dev_used"] = _live
                    _x["dev_limit"] = _dev_limit_of(_x)
                    _x["dev_block"] = int(_rec.get("block") or 0)
                return self._json({"ok": True, "users": rows,
                                   "stats": {"total": len(rows), "active": act,
                                             "expired": len(rows) - act}})

            if path == "/admin/api/visits":
                try:
                    data = json.loads(VISITS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
                with _VISIT_LOCK:
                    for day, ips in _VISIT_BUF.items():
                        rec = data.setdefault(day, {})
                        for ip, n in ips.items():
                            rec[ip] = rec.get(ip, 0) + n
                keys = sorted(data)[-7:]
                series = [{"date": k,
                           "visitors": len(data[k]),
                           "views": sum(data[k].values())} for k in keys]
                tkey = datetime.now(BJT).strftime("%Y-%m-%d")
                trec = data.get(tkey, {})
                return self._json({"ok": True,
                                   "total_visitors": sum(len(v) for v in data.values()),
                                   "total_views": sum(sum(v.values()) for v in data.values()),
                                   "today_visitors": len(trec),
                                   "today_views": sum(trec.values()),
                                   "series": series})

            if path == "/admin/api/user_add" and method == "POST":
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except Exception:
                    body = {}
                name = str(body.get("name") or "").strip()[:32]
                expire = str(body.get("expire") or "").strip()
                if not expire:
                    expire = (datetime.now(BJT) + timedelta(days=30)).strftime("%Y-%m-%d")
                tok = hashlib.sha256(os.urandom(12)).hexdigest()[:12]
                try:
                    d = json.loads(USERS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    d = {"users": []}
                d.setdefault("users", []).append({
                    "name": name or ("VIP" + tok[-4:]), "token": tok, "expire": expire,
                    "created": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"), "hits": 0,
                    "manual": True})  # _PAIDONLY 后台手动新增的号始终可见
                USERS_FILE.write_text(json.dumps({"users": d["users"],
                                                  "updated": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")},
                                                 ensure_ascii=False, indent=1), encoding="utf-8")
                return self._json({"ok": True, "token": tok, "expire": expire,
                                   "name": name or ("VIP" + tok[-4:]),
                                   "url": f"/mcast/sub/{tok}.m3u",
                                   "proxy_url": f"/mcast/sub/{tok}.m3u?proxy=1"})

            if path == "/admin/api/user_del" and method == "POST":
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except Exception:
                    body = {}
                tok = str(body.get("token") or "")
                try:
                    d = json.loads(USERS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    d = {"users": []}
                before = len(d.get("users") or [])
                d["users"] = [x for x in (d.get("users") or []) if x.get("token") != tok]
                USERS_FILE.write_text(json.dumps({"users": d["users"],
                                                  "updated": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")},
                                                 ensure_ascii=False, indent=1), encoding="utf-8")
                return self._json({"ok": True, "removed": before - len(d["users"])})

            if path in ("/admin/api/fanout", "/admin/api/fanout/") and method == "GET":
                with _FAN_LOCK:
                    items = list(_FAN.items())
                    st = dict(_FAN_STAT)
                st["streams"] = len(items)
                st["clients"] = sum(h.clients for _, h in items)
                st["buffer_mb"] = round(_FAN_SIZE / 1048576.0, 1)
                st["top"] = [{"src": k.split("://", 1)[-1][:44], "clients": h.clients,
                              "mb": round(h.wpos / 1048576.0, 1), "alive": h.alive}
                             for k, h in sorted(items, key=lambda x: -x[1].clients)[:8]]
                return self._json(st)

            if path == "/admin/api/segcache" and method == "GET":
                with _SEG_LOCK:
                    st = dict(_SEG_STAT)
                    st["entries"] = len(_SEG_CACHE)
                    st["bytes"] = sum(len(v["body"]) for v in _SEG_CACHE.values())
                    st["ttl"] = _SEG_TTL
                    st["max_bytes"] = _SEG_MAX_BYTES
                return self._json(st)

            if path == "/admin/api/devices" and method == "GET":  # _DEVLIMIT 设备明细
                q2 = parse_qs(urlparse(self.path).query)
                want = (q2.get("token") or [""])[0]
                umap = _users_map()
                out = []
                for _t, _rec in list((_dev_state().get("tokens") or {}).items()):
                    if want and _t != want:
                        continue
                    _me2 = umap.get(_t) or {}
                    out.append({"token": _t, "name": _me2.get("name") or "",
                                "expire": _me2.get("expire") or "",
                                "limit": _dev_limit_of(_me2),
                                "used": len(_dev_list(_t)),
                                "blocked": int((_rec or {}).get("block") or 0),
                                "devices": _dev_list(_t)})
                out.sort(key=lambda x: -x["used"])
                return self._json({"ok": True, "items": out,
                                   "window_min": DEV_WINDOW, "default_limit": DEV_LIMIT})

            if path == "/admin/api/dev_reset" and method == "POST":  # _DEVLIMIT 解绑
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except Exception:
                    body = {}
                _t = str(body.get("token") or "")
                _ip = str(body.get("ip") or "")
                if not _t:
                    return self._json({"ok": False, "error": "bad_token"}, 400)
                _dev_reset(_t, _ip)
                _dev_event(_t, _client_ip(self), self.headers.get("User-Agent") or "", "reset", "/admin")
                return self._json({"ok": True})

            if path == "/admin/api/orders" and method == "GET":  # _PAYORDER
                try:
                    _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    _od = {"orders": []}
                _lst = list(reversed((_od.get("orders") or [])[-200:]))
                return self._json({"ok": True, "orders": _lst,
                                   "pending": sum(1 for x in _lst if x.get("status") in ("pending", "waitpay"))})  # _PAYFALLBACK

            if path == "/admin/api/order_ok" and method == "POST":  # _PAYORDER 审核通过→发token
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except Exception:
                    body = {}
                _oid = str(body.get("id") or "")
                try:
                    _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    return self._json({"ok": False, "error": "no_orders"}, 404)
                _o = next((x for x in _od.get("orders") or [] if x.get("id") == _oid), None)
                if not _o:
                    return self._json({"ok": False, "error": "not_found"}, 404)
                if _o.get("status") in ("pending", "waitpay", "expired"):  # _PAYFALLBACK
                    _tok = hashlib.sha256(os.urandom(12)).hexdigest()[:12]
                    _now = datetime.now(BJT)
                    _exp = (_now + timedelta(days=int(_o.get("days") or 30))).strftime("%Y-%m-%d")
                    try:
                        _d = json.loads(USERS_FILE.read_text(encoding="utf-8"))
                    except Exception:
                        _d = {"users": []}
                    _u_new = {"name": "VIP" + _oid[-4:], "token": _tok,
                              "expire": _exp,
                              "created": _now.strftime("%Y-%m-%d %H:%M"),
                              "hits": 0}
                    if _o.get("phone"):  # _PAYPHONE 后台开通也带上手机号
                        _u_new["phone"] = _o.get("phone")
                    _d.setdefault("users", []).append(_u_new)
                    USERS_FILE.write_text(json.dumps({"users": _d["users"],
                                                      "updated": _now.strftime("%Y-%m-%d %H:%M")},
                                                     ensure_ascii=False, indent=1), encoding="utf-8")
                    _o["status"] = "paid"
                    _o["token"] = _tok
                    _o["expire"] = _exp
                    _o["approved"] = _now.strftime("%Y-%m-%d %H:%M")
                    ORDERS_FILE.write_text(json.dumps({"orders": _od["orders"],
                                                       "updated": _now.strftime("%Y-%m-%d %H:%M")},
                                                      ensure_ascii=False, indent=1), encoding="utf-8")
                return self._json({"ok": True, "order": _o})

            if path == "/admin/api/order_no" and method == "POST":  # _PAYORDER 拒绝
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except Exception:
                    body = {}
                _oid = str(body.get("id") or "")
                try:
                    _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    _od = {"orders": []}
                _o = next((x for x in _od.get("orders") or [] if x.get("id") == _oid), None)
                if _o and _o.get("status") in ("pending", "waitpay", "expired"):  # _PAYFALLBACK
                    _o["status"] = "rejected"
                    ORDERS_FILE.write_text(json.dumps({"orders": _od["orders"],
                                                       "updated": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")},
                                                      ensure_ascii=False, indent=1), encoding="utf-8")
                return self._json({"ok": True})

            if path == "/admin/api/order_del" and method == "POST":  # _PAYORDER 删除订单记录
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except Exception:
                    body = {}
                _oid = str(body.get("id") or "")
                if not _oid:
                    return self._json({"ok": False, "error": "bad_id"}, 400)
                try:
                    _od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
                except Exception:
                    _od = {"orders": []}
                _before = len(_od.get("orders") or [])
                _od["orders"] = [x for x in _od.get("orders") or [] if x.get("id") != _oid]
                _removed = _before - len(_od["orders"])
                if _removed:
                    ORDERS_FILE.write_text(json.dumps({"orders": _od["orders"],
                                                       "updated": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")},
                                                      ensure_ascii=False, indent=1), encoding="utf-8")
                return self._json({"ok": True, "removed": _removed})


            if path == "/admin/api/paymonitor" and method == "GET":  # _PAYRECV 收款监控
                _hb = {}
                try:
                    _hb = json.loads(Path("/opt/mcast-api/data/pay_hb.json").read_text(encoding="utf-8"))
                except Exception:
                    _hb = {}
                try:
                    _allh = json.loads(Path("/opt/mcast-api/data/pay_hits.json").read_text(encoding="utf-8")).get("hits") or []
                except Exception:
                    _allh = []
                _nowts = int(time.time())
                _hbts = int(_hb.get("ts") or 0)
                _today = datetime.now(BJT).strftime("%Y-%m-%d")
                _today_n = sum(1 for h in _allh if str(h.get("time") or "").startswith(_today))
                try:
                    _gaps = json.loads(Path("/opt/mcast-api/data/pay_hb_gaps.json").read_text(encoding="utf-8")).get("gaps") or []
                except Exception:
                    _gaps = []
                _gaps_today = [x for x in _gaps if str(x.get("time") or "").startswith(_today)]
                return self._json({"ok": True,
                                   "gaps": list(reversed(_gaps))[:8],
                                   "gaps_today": len(_gaps_today),
                                   "gaps_total": len(_gaps),
                                   "online": (_nowts - _hbts) < 120,
                                   "hb_time": _hb.get("time", ""),
                                   "hb_ago": (_nowts - _hbts) if _hbts else -1,
                                   "hits": list(reversed(_allh))[:12],
                                   "config": "39.108.79.79/4e05227add9676b2",
                                   "qr": "/mcast/static/tv/assets/img/vmq_config_qr.png",
                                   "stats": {"today": _today_n, "total": len(_allh)}})



            if path == "/admin/api/users" and method == "POST":
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except Exception:
                    return self._json({"ok": False, "error": "bad_json"}, 400)
                users = body.get("users")
                if not isinstance(users, list):
                    return self._json({"ok": False, "error": "bad_payload"}, 400)
                try:
                    cur = json.loads(USERS_FILE.read_text(encoding="utf-8")).get("users") or []
                except Exception:
                    cur = []
                index = {x.get("token"): x for x in cur}
                for u in users[:5000]:
                    if not isinstance(u, dict):
                        continue
                    tok = str(u.get("token") or "")[:64]
                    if not tok:
                        continue
                    _old = index.get(tok) or {}
                    _rec = {"name": str(u.get("name") or "")[:32], "token": tok,
                            "expire": str(u.get("expire") or ""),
                            "created": str(u.get("created") or "") or _old.get("created", ""),
                            "hits": int(u.get("hits") or 0)}
                    for _k in ("phone", "groups", "note", "tag", "max_devices"):  # _GRPSUB 保留附加字段
                        if _k in u:
                            if _k == "groups" and u[_k] is None:  # _GRPSUB2 显式清空
                                continue
                            _rec[_k] = u[_k]
                        elif _k in _old:
                            _rec[_k] = _old[_k]
                    index[tok] = _rec
                keep = list(index.values())
                USERS_FILE.write_text(json.dumps({"users": keep, "updated": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")},
                                                 ensure_ascii=False, indent=1), encoding="utf-8")
                return self._json({"ok": True, "count": len(keep)})

            if path == "/admin/api/logout":
                _ADMIN_SESS.pop(sid, None)
                _sess_save()
                return self._json({"ok": True})

            return self._json({"error": "not_found"}, 404)

        if path in ("/tv", "/tv/") and (Path("/opt/mcast-api/tv.html")).exists():
            return self._send(Path("/opt/mcast-api/tv.html").read_bytes(), "text/html; charset=utf-8")

        if path in ("/ext", "/ext/") and (Path("/opt/mcast-api/ext.html")).exists():
            return self._send(Path("/opt/mcast-api/ext.html").read_bytes(), "text/html; charset=utf-8")

        if path.startswith("/ext/api/"):
            q = path[len("/ext/api/"):]
            if qs:
                q += "?" + urllib.parse.urlencode({k: v[-1] for k, v in qs.items()})
            try:
                r = requests.get("https://api.809899.xyz/" + q, timeout=25,
                                 headers={"X-App-Auth": "iptv-tools-official-v1",
                                          "User-Agent": "Mozilla/5.0"})
                return self._send(r.content, "application/json; charset=utf-8")
            except Exception as e:
                return self._json({"error": f"upstream {type(e).__name__}"}, 502)

        if path == "/sw.js" and (STATIC_DIR / "sw.js").exists():
            body = (STATIC_DIR / "sw.js").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Service-Worker-Allowed", "/mcast/")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/gen" and GEN_PATH.exists():
            return self._send(GEN_PATH.read_bytes(), "text/html; charset=utf-8")

        if path == "/ext/import" and method == "POST":
            # 809899 的源单独存一份，不混进数数采集的主库
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except Exception:
                return self._json({"ok": False, "error": "bad_json"}, 400)
            ip = str(body.get("ip") or "").strip()
            port = str(body.get("port") or "").strip()
            if not port:
                # 上游只给 ip，端口藏在频道地址里
                for c in body.get("channels") or []:
                    try:
                        port = str(urlsplit(c.get("url") or "").port or "")
                        if port:
                            break
                    except Exception:
                        continue
            region = str(body.get("region") or "").strip()
            chans = body.get("channels") or []
            if not ip or not port or not chans:
                return self._json({"ok": False, "error": "missing"}, 400)
            h = f"{ip}:{port}"
            rows = [{"h": h, "n": (c.get("name") or "").strip(),
                     "u": (c.get("url") or "").strip(), "g": region}
                    for c in chans if c.get("url") and c.get("name")]
            with _EXT_LOCK:
                try:
                    ext = json.loads(EXT_PATH.read_text(encoding="utf-8"))
                except Exception:
                    ext = {"nodes": [], "channels": [], "updated": ""}
                ext["channels"] = [c for c in ext.get("channels") or [] if c.get("h") != h] + rows
                ext["nodes"] = [n for n in ext.get("nodes") or [] if n.get("h") != h]
                ext["nodes"].append({"h": h, "region": region, "c": len(rows),
                                     "t": "multicast", "added": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")})
                ext["updated"] = datetime.now(BJT).strftime("%Y-%m-%d %H:%M")
                EXT_PATH.write_text(json.dumps(ext, ensure_ascii=False), encoding="utf-8")
            return self._json({"ok": True, "node": h, "channels": len(rows),
                               "nodes": len(ext["nodes"]), "streams": len(ext["channels"])})

        if path == "/ext/list":
            try:
                ext = json.loads(EXT_PATH.read_text(encoding="utf-8"))
            except Exception:
                ext = {"nodes": [], "channels": []}
            return self._json({"nodes": ext.get("nodes") or [],
                               "streams": len(ext.get("channels") or []),
                               "updated": ext.get("updated") or ""})

        if path in ("/ext/sub.m3u", "/ext/sub.txt"):
            try:
                ext = json.loads(EXT_PATH.read_text(encoding="utf-8"))
            except Exception:
                ext = {"channels": []}
            chans = ext.get("channels") or []
            if path.endswith(".txt"):
                txt = "\n".join(f'{c.get("n")},{c.get("u")}' for c in chans) + "\n"
                return self._send(txt.encode(), "text/plain; charset=utf-8")
            out = ["#EXTM3U"]
            seen = set()
            for c in chans:
                n = c.get("n") or ""
                u = c.get("u") or ""
                if (n, u) in seen or not u:
                    continue
                seen.add((n, u))
                out.append(f'#EXTINF:-1 group-title="{c.get("g") or ""}",{n}')
                out.append(u)
            return self._send(("\n".join(out) + "\n").encode(), "audio/x-mpegurl; charset=utf-8")

        if path == "/api/authtoken":  # _OFFTOKEN 官源入口 token 校验（nginx auth_request 子请求）
            _ouri = self.headers.get("X-Original-URI") or ""
            _uri = _ouri.split("?")[0]
            # 只校验入口：咪咕 /migu/<纯数字>、央视频 *.m3u8；分片 seg.ts 等一律放行
            _is_entry = bool(re.match(r"^/migu/\d+$", _uri)) or _uri.endswith(".m3u8")
            if not _is_entry:
                return self._send(b"", "text/plain", 204)
            _tok = ""
            import urllib.parse as _upx
            for _kv in _ouri.split("?", 1)[-1].split("&"):
                _k, _, _v = _kv.partition("=")
                if _k == "token":
                    _tok = _upx.unquote(_v)
                    break
            _ok = False
            if _tok:
                try:
                    _ul = json.loads(USERS_FILE.read_text(encoding="utf-8")).get("users") or []
                    _me = next((x for x in _ul if x.get("token") == _tok), None)
                    _ok = bool(_me) and (_me.get("expire") or "") >= datetime.now(BJT).strftime("%Y-%m-%d")
                except Exception:
                    _ok = False
            return self._send(b"", "text/plain", 204 if _ok else 403)

        if path == "/api/gen":
            r = gen_token(_client_ip(self))
            if r.get("ok"):
                r["url"] = f"/mcast/sub/{r['token']}.m3u"
                _h = (self.headers.get("Host") or "39-108-79-79.sslip.io").strip()
                r["full_url"] = f"https://{_h}/mcast/sub/{r['token']}.m3u"
            return self._json(r)

        if path == "/api/tokeninfo":
            return self._json(token_info(_client_ip(self), qs.get("token") or ""))

        # 2026-11-27 停用：酒店源独立订阅 /hsub/ 已摘除（酒店/港澳台/国际三类不再采集）
        if path.startswith("/hsub/"):
            return self._json({"error": "not_found"}, 404)

        if path.startswith("/sub/") and path.rsplit(".", 1)[-1] in ("m3u", "txt", "json"):
            ext = path.rsplit(".", 1)[-1]
            tok = path[5:-(len(ext) + 1)]
            d = _load_tokens()
            hit = None
            for day, rec in d.items():
                if tok in rec:
                    hit = rec[tok]
                    break
            # 订阅用户表校验：到期 / 被删除的用户，返回空列表而不是整片地址
            try:
                _u = json.loads(USERS_FILE.read_text(encoding="utf-8")).get("users") or []
            except Exception:
                _u = []
            _me = next((x for x in _u if x.get("token") == tok), None)
            # 用户表是唯一权威：删掉的 token 立即失效（不再回落到 tokens.json）
            if _u and not _me:
                return self._send(b"#EXTM3U\n# \xe7\x94\xa8\xe6\x88\xb7\xe4\xb8\x8d\xe5\xad\x98\xe5\x9c\xa8\n",
                                  "audio/x-mpegurl; charset=utf-8")
            if _me and (_me.get("expire") or "") < datetime.now(BJT).strftime("%Y-%m-%d"):
                return self._send(b"#EXTM3U\n# \xe8\xae\xa2\xe9\x98\x85\xe5\xb7\xb2\xe5\x88\xb0\xe6\x9c\x9f\n",
                                  "audio/x-mpegurl; charset=utf-8")
            if not hit:
                # 后台新增的用户不在 tokens.json 里，只要用户表里有且未到期就放行
                if _me:
                    hit = {"created": _me.get("created") or "", "hits": 0}
                    d.setdefault("_users", {})[tok] = hit
                else:
                    return self._json({"error": "invalid_token"}, 403)
            hit["hits"] = hit.get("hits", 0) + 1
            _save_tokens(d)
            # 2026-11-27 停用 type 参数：三类源已下线，订阅一律按组播全量发
            tp = "multicast"
            dead = {n.get("h") for n in idx.get("nodes") or [] if n.get("st") == "暂时失效"}
            # 和静态订阅同一口径：只给"验通过 + 能解码 + 带宽够"的地址，
            # 否则用户拿到的 token 订阅里全是死链。
            good, live = set(), set()
            for name in ("decodable.json", "playable.json"):
                try:
                    good = set(json.loads((Path("/opt/mcast-api/data") / name).read_text(encoding="utf-8")))
                    if good:
                        break
                except Exception:
                    continue
            try:
                live = set(json.loads(Path("/opt/mcast-api/data/live_urls.json").read_text(encoding="utf-8")))
            except Exception:
                live = set()
            if live:
                good = (good & live) if good else live   # 可解码 ∩ 当前仍验得通
            rows = [c for c in idx.get("channels") or []
                    if (c.get("t") or "multicast") == tp and c.get("h") not in dead
                    and (not good or (c.get("u") or "").strip() in good)]
            try:
                import tplmap
                rows = tplmap.regroup(rows)
            except Exception:
                pass
            # 2026-11-25 频道内按实测速度排序：最快的那条必须是第一条，
            # 否则播放器一上来就选到慢线，后面排得再快也轮不到。
            try:
                _sp2, _lt2 = _sort_tables()
                _rk = _line_rank(_sp2, _lt2)
                _by = {}
                for c in rows:
                    _by.setdefault(c.get("n") or "", []).append(c)
                rows = [c for arr in _by.values()
                        for c in sorted(arr, key=lambda c: _rk((c.get("u") or "").strip()))]
            except Exception:
                pass
            seen, out = set(), ["#EXTM3U"]
            for c in rows:
                name = c.get("n") or ""
                key = (name, (c.get("u") or "").strip())
                if key in seen:
                    continue
                seen.add(key)
                _a = (_el.attrs(name) if _el else "")
                out.append(f'#EXTINF:-1 {_a + " " if _a else ""}group-title="{c.get("g") or ""}",{name}')
                out.append(c.get("u") or "")
            _useproxy = _auto_useproxy(qs)  # _AUTOPEAK
            _fp = (qs.get("proxy") or [""])[-1] == "1" or qs.get("proxy") == "1"
            if _fp:
                try:
                    _root = Path("/opt/mcast-api/static/tv/data/public/sub")
                    _dirs = sorted([d for d in _root.iterdir() if d.is_dir()], key=lambda d: d.name)
                    # _HPROXY 中转模式也要跟随 type（酒店源/港澳台/国外），否则永远发全量
                    _k2 = {"hotel": "hotel", "gangaotai": "gangaotai", "intl": "intl"}.get(tp, "all")
                    _f = _dirs[-1] / (_k2 + ".m3u")
                    if not _f.is_file():
                        _f = _dirs[-1] / "all.m3u"
                    _txt = _filter_m3u_by_groups(_f.read_text(encoding="utf-8"), _allowed_groups(_me))  # _GRPSUB
                    if tp == "hotel":  # _HOTELONE 酒店源订阅只有一个分组
                        _txt = re.sub(r'group-title="[^"]*"', 'group-title="🏨 酒店源"', _txt)
                except Exception:
                    return self._json({"error": "no_sub"}, 404)
                import urllib.parse as _up
                _h = (self.headers.get("Host") or "").strip()
                if not _h or _h.startswith(("127.", "localhost", "0.0.0.0")):
                    _h = "39-108-79-79.sslip.io"
                _base = f"https://{_h}/mcast/play?u="
                out = [_el.header(_h) if _el else "#EXTM3U"]
                try:
                    _exp = (_me or {}).get("expire") or ""
                    _left = (datetime.strptime(_exp, "%Y-%m-%d").date() - datetime.now(BJT).date()).days if _exp else 0
                    _info = f"有效期至 {_exp}（剩 {max(_left,0)} 天）" if _exp else "长期有效"
                except Exception:
                    _info = "有效期未知"
                _info += " · 限 " + str(_dev_limit_of(_me)) + " 台设备"  # _DEVLIMIT
                out.append(f'#EXTINF:-1 group-title="📅 会员有效期",{_member_tag(_me, tok)} · {_info}')
                out.append("http://39.108.79.79/media/promo.mp4")
                # 2026-11-22 新增「更新时间」分组，排在会员有效期下面
                try:
                    _ut = datetime.fromtimestamp(_f.stat().st_mtime, BJT).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    _ut = datetime.now(BJT).strftime("%Y-%m-%d %H:%M")
                out.append(f'#EXTINF:-1 group-title="🕒 更新时间",订阅更新于 {_ut}')
                out.append("http://39.108.79.79/media/promo.mp4")
                _off = "" if tp == "hotel" else _official_groups(_h, tok)  # _OFFTOKEN _HOTELONE
                if _off:
                    _off = _filter_m3u_by_groups(_off, _allowed_groups(_me))  # _GRPSUB2
                    if _off.strip():
                        out.append(_off)
                _g, _n = "", ""
                _promo = "http://39.108.79.79/media/promo.mp4"
                # 2026-11-22 一个频道一条 EXTINF，多条线路跟随其后（proxy 重写不拆条目）
                for _line in _txt.splitlines():
                    if _line.startswith("#EXTINF"):
                        out.append(_line)      # 保留 tvg-id / tvg-logo，只重写地址
                    elif _line.startswith("http"):
                        _u2 = _line.strip()
                        out.append(_u2 if _u2 == _promo else f"https://{_h}/v/{_short_id(_u2)}?t={tok}&p=1")  # _PROXYFLAG 中转强制走服务器
                return self._send(("\n".join(out) + "\n").encode(), "audio/x-mpegurl; charset=utf-8")

            # 统一出口：用户订阅直接读对外站点那份 m3u（data/public/sub/<到期日>/），
            # 保证「全量订阅」和站点上看到的是同一份内容
            try:
                _sub_root = Path("/opt/mcast-api/static/tv/data/public/sub")
                _dirs = sorted([d for d in _sub_root.iterdir() if d.is_dir()], key=lambda d: d.name)
                if _dirs:
                    _rg = (qs.get("region") or [""])[-1] if isinstance(qs.get("region"), list) else (qs.get("region") or "")
                    _key = {"multicast": (_rg or "all").upper() if _rg else "all",
                            "hotel": "hotel", "gangaotai": "gangaotai", "intl": "intl"}.get(tp, "all")
                    _f = _dirs[-1] / f"{_key}.m3u"
                    if not _f.is_file():
                        _f = _dirs[-1] / "all.m3u"
                    if _f.is_file():
                        _txt = _filter_m3u_by_groups(_f.read_text(encoding="utf-8"), _allowed_groups(_me))  # _GRPSUB
                        if tp == "hotel":  # _HOTELONE 酒店源订阅只有一个分组
                            _txt = re.sub(r'group-title="[^"]*"', 'group-title="🏨 酒店源"', _txt)
                        # 订阅信息分组放最前：到期时间 + 宣传片
                        try:
                            _exp = (_me or {}).get("expire") or ""
                            if _exp:
                                _left = (datetime.strptime(_exp, "%Y-%m-%d").date()
                                         - datetime.now(BJT).date()).days
                                _info = (f"有效期至 {_exp}（剩 {max(_left, 0)} 天）"
                                         + ("· 当前中转" if _useproxy else "· 当前直连"))  # _AUTOPEAK
                            else:
                                _info = "长期有效"
                        except Exception:
                            _info = "有效期未知"
                        _info += " · 限 " + str(_dev_limit_of(_me)) + " 台设备"  # _DEVLIMIT
                        try:
                            _ut = datetime.fromtimestamp(_f.stat().st_mtime, BJT).strftime("%Y-%m-%d %H:%M")
                        except Exception:
                            _ut = datetime.now(BJT).strftime("%Y-%m-%d %H:%M")
                        # _SUBTOKEN 全部线路统一走 play 代理并注入用户 token
                        from urllib.parse import quote as _uq
                        _ph = (self.headers.get("Host") or "").strip() or "39-108-79-79.sslip.io"
                        _pbase = f"https://{_ph}/mcast/play?u="
                        _rw = []
                        for _ln in _txt.splitlines():
                            if _ln.startswith("http") and "/media/promo" not in _ln:
                                _rw.append(f"https://{_ph}/v/{_short_id(_ln.strip())}?t={tok}"
                                           + ("&p=1" if _useproxy else ""))  # _AUTOPEAK 高峰走中转
                            else:
                                _rw.append(_ln)
                        _txt = "\n".join(_rw) + "\n"
                        _head = (f'#EXTINF:-1 group-title="📅 会员有效期",{_member_tag(_me, tok)} · {_info}\n'
                                 f'http://39.108.79.79/media/promo.mp4\n'
                                 f'#EXTINF:-1 group-title="🕒 更新时间",订阅更新于 {_ut}\n'
                                 f'http://39.108.79.79/media/promo.mp4\n'
                                 + ("" if tp == "hotel" else _filter_m3u_by_groups(_official_groups((self.headers.get("Host") or ""), tok), _allowed_groups(_me))) + "\n")  # _OFFTOKEN _GRPSUB3 _HOTELONE
                        if _txt.startswith("#EXTM3U"):
                            _first, _sep, _rest = _txt.partition("\n")
                            _txt = _first + "\n" + _head + _rest.lstrip("\n")

                        if ext == "txt":
                            # 2026-11-27 txt 也带分组：分组名,#genre#（DIYP / 影视仓 / 电视家都认）
                            _out, _nm, _lastg = [], "", None
                            for _line in _txt.splitlines():
                                if _line.startswith("#EXTINF"):
                                    _gm = re.search(r'group-title="([^"]*)"', _line)
                                    _g = _gm.group(1) if _gm else ""
                                    _nm = _line.rsplit(",", 1)[-1].strip()
                                    if _g and _g != _lastg:
                                        _out.append(f"{_g},#genre#")
                                        _lastg = _g
                                elif _line.startswith("http"):
                                    _out.append(f"{_nm},{_line}")
                            return self._send(("\n".join(_out) + "\n").encode(),
                                              "text/plain; charset=utf-8")
                        return self._send(_txt.encode(), "audio/x-mpegurl; charset=utf-8")
            except Exception:
                pass

            if False:
                import urllib.parse as _up
                base = f"https://{(self.headers.get('Host') or '39-108-79-79.sslip.io').strip()}/mcast/play?u="
                out = ["#EXTM3U"]
                for c in rows:
                    out.append(f'#EXTINF:-1 group-title="{c.get("g") or ""}",{c.get("n") or ""}')
                    out.append(base + _up.quote(c.get("u") or "", safe=""))
                return self._send(("\n".join(out) + "\n").encode(),
                                  "audio/x-mpegurl; charset=utf-8")

            if ext == "json":
                payload = {"type": tp, "count": len(seen),
                           "results": [{"n": c.get("n"), "g": c.get("g"), "h": c.get("h"),
                                        "u": c.get("u")} for c in rows]}
                return self._send(json.dumps(payload, ensure_ascii=False).encode(),
                                  "application/json; charset=utf-8")
            if ext == "txt":
                lines, _lg = [], None
                for c in rows:
                    _g = c.get("g") or ""
                    if _g and _g != _lg:
                        lines.append(f"{_g},#genre#")
                        _lg = _g
                    lines.append(f'{c.get("n")},{c.get("u")}')
                return self._send(("\n".join(lines) + "\n").encode(), "text/plain; charset=utf-8")
            body = ("\n".join(out) + "\n").encode("utf-8")
            return self._send(body, "audio/x-mpegurl; charset=utf-8")

        if path == "/api/tpl":  # _DATASTOP2 模板改走鉴权接口
            try:
                return self._send(Path("/opt/mcast-api/static/tpl.txt").read_bytes(),
                                  "text/plain; charset=utf-8")
            except Exception:
                return self._json({"error": "not_found"}, 404)

        if path == "/api/health":
            today = date.today().isoformat()
            added = {"multicast": 0, "hotel": 0, "gangaotai": 0, "intl": 0}
            for n in idx.get("nodes") or []:
                if str(n.get("fs") or "")[:10] == today:
                    t = n.get("t") or "multicast"
                    added[t] = added.get(t, 0) + 1
            _st = dict(idx.get("stats") or {})   # _SRCJOIN 顶部统计把源仓库也算进去
            try:
                _ext_ch0, _ext_nm0 = _ext_index()
                _hs0, _nm0, _cnt0 = set(), set(), 0
                for _c0 in list(idx.get("channels") or []) + list(_ext_ch0):
                    _h0, _n0 = _c0.get("h"), _c0.get("n")
                    if _h0 and _n0:
                        _hs0.add(_h0); _nm0.add(_n0); _cnt0 += 1
                if _cnt0:
                    _st.update({"nodes": len(_hs0), "streams": _cnt0, "channels": len(_nm0)})
            except Exception:
                pass
            return self._json({"ok": True, "generated_at": idx.get("generated_at"),
                               "stats": _st,
                               "added_today": added,
                               "api": {"today": _cnt["today"], "total": _cnt["total"]}})

        if path == "/api/regions":
            tp0 = (qs.get("type") or "").lower()
            rs = [r for r in idx.get("regions") or [] if not tp0 or r.get("type") == tp0]
            return self._json({"generated_at": idx.get("generated_at"), "regions": rs})

        # 与 api.809899.xyz/extract_multicast 完全同构的兼容端点
        if path in ("/extract_multicast", "/api/extract_multicast"):
            try:
                lim = min(int(qs.get("limit", "200")), 1000)
            except ValueError:
                lim = 200
            return self._json(build_extract(idx, qs.get("keyword", ""), lim))

        region = qs.get("region", "")
        name, _, risp = region.partition("-")
        isp = qs.get("isp") or risp.strip()
        node_q = qs.get("node", "")
        kw = (qs.get("q") or "").lower()
        group = (qs.get("group") or "").lower()

        tp = (qs.get("type") or "").lower()
        nodes = [n for n in idx.get("nodes") or []
                 if match_region(n, name, isp)
                 and (not tp or n.get("t") == tp)
                 and (not node_q or n.get("h") == node_q)
                 and (qs.get("include_dead") == "1" or n.get("st") != "暂时失效")]

        if path == "/api/nodes":
            # 把 809899 外部库的网关也并进列表，用 src 区分来源
            try:
                ext = json.loads(EXT_PATH.read_text(encoding="utf-8"))
            except Exception:
                ext = {"nodes": [], "channels": []}
            ext_cnt = {}
            for c in ext.get("channels") or []:
                ext_cnt[c.get("h")] = ext_cnt.get(c.get("h"), 0) + 1
            try:
                st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            except Exception:
                st = {}
            merged = list(nodes)
            have = {n.get("h") for n in nodes}
            for n in ext.get("nodes") or []:
                h = n.get("h")
                if not h or h in have:
                    continue
                region = n.get("region") or ""
                v = st.get(h) or {}
                lo = v.get("last_ok") or ""
                fails = v.get("fails", 0)
                if not v:
                    stt = "未验证"
                else:
                    stale = True
                    if lo:
                        try:
                            tt = datetime.strptime(str(lo)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJT)
                            stale = (datetime.now(BJT) - tt).total_seconds() > 7200
                        except Exception:
                            stale = True
                    stt = "暂时失效" if (fails >= 3 and stale) else "正常"
                merged.append({"h": h, "p": "", "pn": norm_prov(region),
                               "isp": region.split()[-1] if region else "",
                               "c": ext_cnt.get(h, n.get("c") or 0), "t": "multicast",
                               "fs": (str(v.get("first_seen") or "")[:16].replace("T", " ")
                                      or n.get("added") or ""),
                               "days": None, "fails": fails, "lo": str(lo)[:19].replace("T", " "),
                               "label": region or "809899 外部源",
                               "st": stt, "new": stt == "正常" and not v.get("first_seen") is None
                                      and str(v.get("first_seen") or "")[:10] == datetime.now(BJT).strftime("%Y-%m-%d"),
                               "src": "809899"})
            return self._json({"count": len(merged), "nodes": merged})

        if path != "/api/multicast":
            return self._json({"error": "not_found"}, 404)

        reg = (qs.get("region") or "").upper()
        _ext_ch, _ext_nm = _ext_index()   # _SRCJOIN 源仓库(809899)频道一并参与
        allow = {n["h"] for n in nodes} | set(_ext_nm)
        if reg:
            allow = {n["h"] for n in nodes if (n.get("p") or "").upper() == reg}
            allow |= {_h for _h, _n2 in _ext_nm.items()
                      if (_n2.get("p") or "").upper() == reg}
        _node = (qs.get("node") or "").strip()   # _SRCJOIN 按单台网关过滤（原来这个参数被忽略，点进去是全量）
        if _node:
            allow = {_node}
        rows = [c for c in list(idx.get("channels") or []) + list(_ext_ch)
                if c.get("h") in allow and (not tp or c.get("t") == tp)]
        if kw:
            rows = [c for c in rows if kw in (c.get("n") or "").lower()]
        if group:
            rows = [c for c in rows if group in (c.get("g") or "").lower()]

        # live=1：返回前现场验流，只给此刻能播的（慢 3~8 秒，但播放器不会一片红）
        if (qs.get("live") or "") in ("1", "true", "yes"):
            total_before = len(rows)
            rows = live_filter(rows)
            print(f"[live] {len(rows)}/{total_before} 条此刻可播", flush=True)

        # dedupe=1：同名频道只留一条（播放器只试第一条，多个地址反而更容易撞上死的）
        if (qs.get("dedupe") or "") in ("1", "true", "yes"):
            seen = set()
            uniq = []
            for c in rows:
                k = c.get("n") or ""
                if k in seen:
                    continue
                seen.add(k)
                uniq.append(c)
            rows = uniq

        # m3u/txt 一般给播放器整包订阅，默认不截断；json 默认 500 条够调试
        fmt = (qs.get("format") or "json").lower()
        default_limit = "20000" if fmt in ("m3u", "txt") else "500"
        try:
            limit = min(int(qs.get("limit", default_limit)), 20000)
        except ValueError:
            limit = int(default_limit)
        total = len(rows)
        rows = rows[:limit]

        if fmt == "m3u":
            body = "#EXTM3U\n" + "\n".join(
                f'#EXTINF:-1 group-title="{c.get("g") or ""}",{c.get("n")}\n{c.get("u")}' for c in rows)
            return self._send(body.encode("utf-8"), "audio/x-mpegurl; charset=utf-8")
        if fmt == "txt":
            body = "\n".join(f'{c.get("n")},{c.get("u")}' for c in rows)
            return self._send(body.encode("utf-8"), "text/plain; charset=utf-8")

        fields = qs.get("fields")
        if fields:
            keys = [f.strip() for f in fields.split(",")]
            rows = [{k: r.get(k) for k in keys} for r in rows]

        return self._json({"type": "multicast", "generated_at": idx.get("generated_at"),
                           "count": len(rows), "total": total, "nodes": len(allow),
                           "results": rows})


Handler.do_HEAD = Handler.do_GET


def _monitor_online():
    """监控端心跳 3 分钟内视为在线 _MONFLAG"""
    try:
        _h = json.loads(Path("/opt/mcast-api/data/pay_hb.json").read_text(encoding="utf-8"))
        return int(time.time()) - int(_h.get("ts") or 0) < 180
    except Exception:
        return False


def _pay_auto_match():
    """后台自动匹配：到账即开通，不依赖前端轮询①_PAYAUTOMATCH"""
    try:
        od = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    orders = od.get("orders") or []
    now_ts = int(time.time())
    hp = Path("/opt/mcast-api/data/pay_hits.json")
    lp = "/opt/mcast-api/data/pay_hits.lock"
    changed = False
    for o in orders:
        if o.get("status") not in ("waitpay", "expired"):
            continue
        ots = int(o.get("ts") or 0)
        if not ots or now_ts - ots > 3600:
            continue
        want = round(float(o.get("amount_f") or 0), 2)
        if want <= 0:
            continue
        hit = None
        with open(lp, "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                try:
                    hd = json.loads(hp.read_text(encoding="utf-8"))
                except Exception:
                    hd = {"hits": []}
                for h in hd.get("hits") or []:
                    if h.get("used_by"):
                        continue
                    if (abs(float(h.get("price") or 0) - want) < 0.005
                            and int(h.get("ts") or 0) >= ots - 120):
                        h["used_by"] = o.get("id")
                        hit = h
                        break
                if hit:
                    hp.write_text(json.dumps(hd, ensure_ascii=False, indent=1), encoding="utf-8")
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)
        if not hit:
            continue
        now = datetime.now(BJT)
        exp = (now + timedelta(days=int(o.get("days") or 30))).strftime("%Y-%m-%d")
        tok = hashlib.sha256(os.urandom(12)).hexdigest()[:12]
        try:
            ud = json.loads(USERS_FILE.read_text(encoding="utf-8"))
        except Exception:
            ud = {"users": []}
        ud.setdefault("users", []).append({
            "name": "VIP" + str(o.get("id"))[-4:], "token": tok, "expire": exp,
            "created": now.strftime("%Y-%m-%d %H:%M"), "hits": 0, "phone": o.get("phone", "")})
        USERS_FILE.write_text(json.dumps({"users": ud["users"],
                                          "updated": now.strftime("%Y-%m-%d %H:%M")},
                                         ensure_ascii=False, indent=1), encoding="utf-8")
        o["status"] = "paid"
        o["token"] = tok
        o["expire"] = exp
        o["approved"] = now.strftime("%Y-%m-%d %H:%M") + "（自动到账）"
        o["hit_price"] = hit.get("price")
        changed = True
    if changed:
        ORDERS_FILE.write_text(json.dumps({"orders": orders,
                                           "updated": datetime.now(BJT).strftime("%Y-%m-%d %H:%M")},
                                          ensure_ascii=False, indent=1), encoding="utf-8")


# _TRIALPURGE 免费试用号到期后自动清理，不占用会员管理位置
_TRIAL_LOCK = threading.Lock()


def _is_trial_user(u):
    return str(u.get("name") or "").startswith("试用")


def _purge_expired_trials():
    """删除 name 以「试用」开头、且到期日早于今天的用户；付费号/手动号不动。"""
    try:
        with _TRIAL_LOCK:
            if not USERS_FILE.is_file():
                return 0
            d = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            rows = d.get("users") or []
            today = datetime.now(BJT).strftime("%Y-%m-%d")
            keep, drop = [], []
            for u in rows:
                exp = str(u.get("expire") or "")
                if _is_trial_user(u) and not u.get("manual") and exp and exp < today:
                    drop.append(u)
                else:
                    keep.append(u)
            if not drop:
                return 0
            try:
                shutil.copy2(str(USERS_FILE), str(USERS_FILE) + ".bak.purge")
            except Exception:
                pass
            d["users"] = keep
            d["updated"] = datetime.now(BJT).strftime("%Y-%m-%d %H:%M")
            USERS_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
            print("[purge] 清理到期试用号 %d 个：%s" % (
                len(drop), ", ".join(str(x.get("name") or "") for x in drop)), flush=True)
            return len(drop)
    except Exception as _e:
        print("[purge] 失败:", _e, flush=True)
        return 0


def trial_purge_loop():
    while True:
        try:
            _purge_expired_trials()
        except Exception:
            pass
        time.sleep(300)


def pay_match_loop():
    while True:
        try:
            _pay_auto_match()
        except Exception:
            pass
        time.sleep(4)


def main():
    _load_cnt()
    _sess_load()
    load_index(force=True)
    threading.Thread(target=visits_loop, daemon=True).start()
    threading.Thread(target=pay_match_loop, daemon=True).start()
    threading.Thread(target=trial_purge_loop, daemon=True).start()  # _TRIALPURGE
    class _Srv(ThreadingHTTPServer):  # _TCPTUNE 并发上来时别把新连接丢掉
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = 128

    srv = _Srv((BIND, PORT), Handler)

    def _graceful(signum=None, frame=None):  # _DEVLIMIT 退出前把设备表/短链表落盘，避免重启丢数据
        try:
            _dev_flush(True)
        except Exception:
            pass
        try:
            with _SHORT_LOCK:
                _SHORT["dirty"] = True
                _SHORT["last"] = 0
            _short_save()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass
        os._exit(0)

    import signal as _sig
    for _s in ("SIGTERM", "SIGINT"):
        try:
            _sig.signal(getattr(_sig, _s), _graceful)
        except Exception:
            pass
    print(f"[mcast] 监听 http://{BIND}:{PORT}  索引 {INDEX_PATH}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        _graceful()


if __name__ == "__main__":
    main()
