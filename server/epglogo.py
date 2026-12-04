#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""台标 + EPG 元数据（2026-11-27）

复用服务器上已有的两套资源，台标全部本地化，播放器不依赖外网 CDN：
  台标：/www/wwwroot/logos/tak/<md5>.png       —— Tak 标准台标（已下载 1300+ 张）
        /www/wwwroot/logos/<hash>.png          —— 原有截图台标（3989 张）
  EPG ：/opt/iptv-auth/data/epg_channels.json  —— 1688 个 channel id
输出 #EXTINF 需要的 tvg-id / tvg-name / tvg-logo，以及 #EXTM3U 的 x-tvg-url。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

SRC_DIR = Path("/opt/iptv-auth/data")
LOGOS_JSON = SRC_DIR / "logos.json"
ICON_JSON = SRC_DIR / "iconList.json"
EPG_JSON = SRC_DIR / "epg_channels.json"
LOGO_DIR = Path("/www/wwwroot/logos")

DEFAULT_HOST = os.environ.get("MCAST_HOST", "39-108-79-79.sslip.io").strip() or "39-108-79-79.sslip.io"

TTL = 300.0
_LOCK = threading.Lock()
_C = {"ts": 0.0, "logo": {}, "epg": {}, "ids": set(), "keys": []}

# 繁体 → 简体（只收频道名常见字，避免引入 opencc）
_T2S = str.maketrans({
    "臺": "台", "視": "视", "衛": "卫", "東": "东", "龍": "龙", "華": "华",
    "國": "国", "際": "际", "劇": "剧", "場": "场", "紀": "纪", "實": "实",
    "鳳": "凤", "灣": "湾", "廣": "广", "電": "电", "頻": "频",
    "綜": "综", "藝": "艺", "財": "财", "經": "经", "聞": "闻",
    "戲": "戏", "兒": "儿", "動": "动", "畫": "画", "樂": "乐",
    "軍": "军", "農": "农", "業": "业", "錄": "录", "體": "体",
})

_RE_BRACKET = re.compile(r"[（(][^)）]*[)）]")
_RE_SYM = re.compile(r"[\s\-_·、.·（）()【】\[\]\u200b\u200c\ufeff]")
_RE_CCTV = re.compile(r"^(CCTV|CGTN)[\s\-_]*(\d{1,2})\s*(\+|PLUS)?", re.I)
# CCTV 编号后面的节目描述词：只有这些才允许用「CCTVn」的整体台标/EPG，
# 否则「CCTV4欧洲」「CCTV5+赛事」会被错配到 CCTV4 / CCTV5
_DESC = ("综合", "财经", "综艺", "中文国际", "体育", "体育赛事", "电影", "国防军事",
         "电视剧", "纪录", "科教", "戏曲", "社会与法", "新闻", "少儿", "音乐",
         "农业农村", "奥林匹克", "超高清", "4K", "HD", "")


def norm(s: str) -> str:
    s = (s or "").replace("\u200b", "").replace("\u200c", "").replace("\ufeff", "").strip().upper()
    s = s.translate(_T2S)
    s = _RE_BRACKET.sub("", s)
    s = _RE_SYM.sub("", s)
    for suf in ("高清", "超清", "蓝光", "标清", "HD", "1080P", "720P"):
        if s.endswith(suf):
            s = s[:-len(suf)]
            break
    return s


def _strip_tail(k: str) -> str:
    for suf in ("频道", "节目", "电视台", "电视", "台"):
        if k.endswith(suf) and len(k) - len(suf) >= 2:
            return k[:-len(suf)]
    return k


def _tak_file(key: str) -> Path:
    return LOGO_DIR / "tak" / (hashlib.md5(key.encode("utf-8")).hexdigest()[:12] + ".png")


def _build():
    logo: dict[str, str] = {}
    epg: dict[str, str] = {}
    ids: set[str] = set()

    # 1) Tak 标准台标（最规整，优先；本地有图就本地出，没有才回落 CDN）
    try:
        for k, v in (json.loads(ICON_JSON.read_text(encoding="utf-8")) or {}).items():
            nk = norm(k) or k
            if not v or nk in logo:
                continue
            p = _tak_file(nk)
            if p.is_file() and p.stat().st_size > 300:
                logo[nk] = "/logos/tak/" + p.name
            else:
                logo[nk] = v
    except Exception:
        pass
    # 2) logos.json 原有截图：zzf.new.tg 的图本机 /www/wwwroot/logos 就有，改本域名直出
    try:
        lj = (json.loads(LOGOS_JSON.read_text(encoding="utf-8")) or {}).get("logos") or {}
        for k, v in lj.items():
            nk = norm(k) or k
            if nk in logo or not v:
                continue
            if "zzf.new.tg/data/logos/" in v:
                fn = os.path.basename(v)
                if (LOGO_DIR / fn).is_file():
                    logo[nk] = "/logos/" + fn
                continue          # 本地没图就不写，别指向 github pages 的失效图
            logo[nk] = v
    except Exception:
        pass

    try:
        for n in (json.loads(EPG_JSON.read_text(encoding="utf-8")) or []):
            n = str(n).strip()
            if n:
                ids.add(n)
                epg.setdefault(norm(n) or n, n)
    except Exception:
        pass

    with _LOCK:
        _C.update({"ts": time.time(), "logo": logo, "epg": epg, "ids": ids,
                   "keys": list(epg.keys())})


def _ensure():
    if time.time() - _C["ts"] > TTL or not _C["logo"]:
        _build()


def reload() -> None:
    with _LOCK:
        _C["ts"] = 0.0
    _ensure()


def logo_of(name: str) -> str:
    """返回台标地址：本地图以 /logos/ 开头（调用方拼域名），外链原样返回。"""
    _ensure()
    k = norm(name)
    if not k:
        return ""
    m = _C["logo"]
    if k in m:
        return m[k]
    k2 = _strip_tail(k)
    if k2 in m:
        return m[k2]
    mm = _RE_CCTV.match(k)
    if mm and k[mm.end():] in _DESC:
        c = ("CCTV" if mm.group(1).upper() == "CCTV" else "CGTN") + mm.group(2)
        if mm.group(3):
            c += "+"
        if c in m:
            return m[c]
    i = k.find("卫视")
    if i > 0:
        c = k[: i + 2]
        if c in m:
            return m[c]
    return ""


def tvg_id(name: str) -> str:
    """频道名 → EPG channel id；匹不到返回空（宁可没节目单，也不要错频道）。"""
    _ensure()
    k = norm(name)
    if not k:
        return ""
    epg, ids, keys = _C["epg"], _C["ids"], _C["keys"]
    if k in epg:
        return epg[k]
    k2 = _strip_tail(k)
    if k2 in epg:
        return epg[k2]
    mm = _RE_CCTV.match(k)
    if mm and k[mm.end():] in _DESC:
        c = ("CCTV" if mm.group(1).upper() == "CCTV" else "CGTN") + mm.group(2)
        if mm.group(3) and (c + "+") in ids:
            return c + "+"
        if c in ids:
            return c
        if c + "HD" in ids:
            return c + "HD"
    if "4K" in k:
        for c in (k, k.replace("4K", ""), "CCTV4K"):
            if c and c in ids:
                return c
    i = k.find("卫视")
    if i > 0:
        c = k[: i + 2]
        if c in epg:
            return epg[c]
        if c in ids:
            return c
    if len(k) >= 4:
        cands = [x for x in keys
                 if (x.startswith(k) or k.startswith(x)) and 0 < abs(len(x) - len(k)) <= 3]
        if len(cands) == 1:
            return epg[cands[0]]
    return ""


def _host(host: str = "") -> str:
    h = (host or DEFAULT_HOST).split(":")[0].strip()
    if not h or h.startswith(("127.", "localhost", "0.0.0.0", "[::1]")):
        h = DEFAULT_HOST
    return h


def has_id(tid: str) -> bool:
    """该 tvg-id 是否真在 EPG 里（用来剔掉源里自造的 id）。"""
    _ensure()
    return bool(tid) and tid in _C["ids"]


def attrs(name: str, host: str = "") -> str:
    """#EXTINF 属性串：有 tvg-id 才写 tvg-name，有图才写 tvg-logo（空值不占体积）。"""
    n = (name or "").strip()
    if not n:
        return ""
    n = n.replace('"', "")
    parts = []
    tid = tvg_id(n)
    if tid:
        parts.append('tvg-id="%s"' % tid.replace('"', ""))
        parts.append('tvg-name="%s"' % n)
    lg = logo_of(n)
    if lg:
        if lg.startswith("/"):
            lg = "https://%s%s" % (_host(host), lg)
        parts.append('tvg-logo="%s"' % lg.replace('"', ""))
    return " ".join(parts)


def extinf(name: str, group: str, host: str = "") -> str:
    """完整 #EXTINF 行（属性为空时退回老格式，保证兼容老播放器）。"""
    a = attrs(name, host)
    g = (group or "").replace('"', "")
    return '#EXTINF:-1 %sgroup-title="%s",%s' % (a + " " if a else "", g, name)


def header(host: str = "") -> str:
    h = _host(host)
    return '#EXTM3U x-tvg-url="https://%s/epg/t.xml.gz"' % h


if __name__ == "__main__":
    reload()
    print("台标 %d 个 / EPG %d 个" % (len(_C["logo"]), len(_C["epg"])))
    loc = sum(1 for v in _C["logo"].values() if v.startswith("/"))
    print("本地台标 %d / 外链 %d" % (loc, len(_C["logo"]) - loc))
    for n in ("CCTV-1 综合", "湖南卫视高清", "CCTV-5+ 体育赛事", "广西卫视", "CCTV-16 4K"):
        print(n, "|", tvg_id(n), "|", logo_of(n))
