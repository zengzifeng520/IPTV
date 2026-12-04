#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验流证据链（_EVIDENCE）

把几份分散的数据拼成「每个频道 → 每条线路」的可核查记录：

  mcast_index.json   频道 → 线路（n 频道名 / h 网关 / u 地址 / g 分组）
  url_state.json     每条地址：streak 连续成功、last_ok 最后验通、fails 连败、decodable 解码
  live_urls.json     最近一轮真正验通的地址集合（订阅重建直接复用它）
  nodes_state.json   每台网关：fails、last_ok（判"死网关"用）
  speed.json         每台网关实测码率 mbps（吞吐是网关级，不是单条线路）
  decodable.json     历史可解码集合（url_state 没写 decodable 时兜底）

判定口径对齐 build_subs.py，避免"后台说能发、订阅里却没有"：
  STABLE_STREAK = 1    本轮验通即发
  FRESH_MIN     = 40   距上次成功超过 40 分钟不再发（下一轮重建时会掉）
  SKIP_UHD      = True 4K/8K 不进订阅
  LINES_PER_CH  = 10   每频道最多发 10 条（按实测码率降序）
  网关 fails>=3 且 2 小时内无成功 → 整台判死，其线路不发

注意：01:00–07:00 是夜间停跑窗口，这段时间 last_ok 会自然超过 40 分钟，
所以「本轮验通」以 live_urls.json 为准，并单独标注批次时间，避免把停跑误判成故障。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DATA = Path("/opt/mcast-api/data")
SUB_ROOT = Path("/opt/mcast-api/static/tv/data/public/sub")
BJT = timezone(timedelta(hours=8))

FRESH_MIN = 40
STABLE_STREAK = 1
SKIP_UHD = False   # 2026-11-24：4K/8K 已放开，证据链按真实口径判定
LINES_PER_CH = int(os.environ.get("MCAST_LINES", "10"))
GOOD_MBPS = 6.0      # 1080p H.264 一般 4–8 Mbps，取 6 作为"吞吐达标"线
LOW_MBPS = 3.0

_CACHE = {"sig": None, "payload": None}
_LOCK = threading.Lock()


def _load(name, default):
    try:
        return json.loads((DATA / name).read_text(encoding="utf-8"))
    except Exception:
        return default


def _mtime(name):
    try:
        return os.path.getmtime(DATA / name)
    except OSError:
        return 0


def _sig():
    return tuple(round(_mtime(f), 3) for f in
                 ("mcast_index.json", "url_state.json", "live_urls.json",
                  "nodes_state.json", "speed.json", "decodable.json"))


def _bjt(ts):
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, BJT).strftime("%m-%d %H:%M")


def _dead_hosts():
    """返回 {网关: 连败次数}。判死口径同 build_subs：fails>=3 且 2 小时内无成功。

    注意「死」指拉不出可用流，不代表主机离线——实测多台被判死的网关 TCP 端口仍然通，
    只是 GET 拿不到有效 TS，所以文案里不能写"主机不可达"。
    """
    st = _load("nodes_state.json", {}) or {}
    now = time.time()
    dead = {}
    for h, v in st.items():
        try:
            f = int(v.get("fails") or 0)
            if f < 3:
                continue
            lo = str(v.get("last_ok") or "")
            ts = datetime.fromisoformat(lo).timestamp() if lo else 0
        except Exception:
            f, ts = 0, 0
        if now - ts > 7200:
            dead[h] = f
    return dead


def _num(x, default=0):
    try:
        return float(x)
    except Exception:
        return float(default)


def _sub_at():
    """最新一份订阅的生成时间，用来回答"我现在看到的订阅是哪一轮"。"""
    try:
        dirs = sorted([d for d in SUB_ROOT.iterdir() if d.is_dir()], key=lambda d: d.name)
        if not dirs:
            return 0, ""
        f = dirs[-1] / "all.m3u"
        return os.path.getmtime(f), f.name
    except Exception:
        return 0, ""


def _build():
    idx = _load("mcast_index.json", {}) or {}
    st = _load("url_state.json", {}) or {}
    speed = _load("speed.json", {}) or {}
    dec_list = _load("decodable.json", []) or []
    live_list = _load("live_urls.json", []) or []
    dec_set = set(dec_list) if isinstance(dec_list, list) else set()
    live_set = set(live_list) if isinstance(live_list, list) else set()
    dead = _dead_hosts()

    nodes = {}
    for n in idx.get("nodes") or []:
        if n.get("h"):
            nodes[n["h"]] = n

    now = time.time()
    live_at = _mtime("live_urls.json")
    state_at = _mtime("url_state.json")
    sub_ts, sub_name = _sub_at()

    chans: dict[str, dict] = {}
    seen_pairs = set()

    for c in idx.get("channels") or []:
        name = (c.get("n") or "").strip()
        url = (c.get("u") or "").strip()
        host = (c.get("h") or "").strip()
        grp = (c.get("g") or "").strip()
        if not name or not url:
            continue
        key = (name, url)
        if key in seen_pairs:      # 同一地址被重复收录时只留一条
            continue
        seen_pairs.add(key)

        node = nodes.get(host) or {}
        prov = (node.get("pn") or "").strip()
        if not prov:               # ext 节点没有省名，用分组前缀兜底
            prov = grp.split(" ")[0] if grp else ""

        v = st.get(url) or {}
        last = _num(v.get("last_ok"))
        streak = int(_num(v.get("streak")))
        fails = int(_num(v.get("fails")))
        age = round((now - last) / 60.0, 1) if last > 0 else None

        in_live = url in live_set
        dec = v.get("decodable")
        if dec is None:
            dec = (url in dec_set) if dec_set else None
        else:
            dec = bool(dec)
        # 解码结论只有在"最近一轮解码扫描覆盖到的地址"上才是新的
        dec_src = "scan" if in_live else ("old" if dec is not None else "")

        sp = speed.get(host) or {}
        mbps = sp.get("mbps")
        ms = sp.get("ms")

        up = name.upper()
        uhd = ("4K" in up or "8K" in up or "HEVC" in up)
        fresh = last > 0 and age is not None and age <= FRESH_MIN
        host_dead = host in dead

        # 发布判定：顺序与 build_subs 一致
        if host_dead:
            ok, why = False, "网关连败 %d 次、超 2 小时无成功（端口可能仍通，但拉不出流）" % dead.get(host, 0)
        elif in_live:
            ok, why = True, "本轮验通（%s 批次）" % (_bjt(live_at) or "最近一轮")
        elif fresh:
            ok, why = True, "40 分钟内验通"
        elif last <= 0:
            ok, why = False, "从未验通"
        else:
            ok, why = False, "已 %s 未验通（超过 %d 分钟）" % (_hm(age), FRESH_MIN)

        if ok and streak < STABLE_STREAK:
            ok, why = False, "连续验通次数不足"
        if ok and dec is False:
            # decodable 在订阅生成里只作补充、不硬性拦截，这里要说清楚，否则"✘ 却能发"看着矛盾
            why += "｜解码未达标，仅作备用"

        line = {
            "u": url, "h": host, "p": prov, "isp": (node.get("isp") or "").strip(),
            "streak": streak, "fails": fails, "last": round(last, 1), "age": age,
            "dec": dec, "dec_src": dec_src, "mbps": mbps, "ms": ms,
            "live": in_live, "dead": host_dead,
            "ok": ok, "why": why,
        }
        ch = chans.get(name)
        if ch is None:
            ch = chans[name] = {"n": name, "g": grp, "p": prov, "lines": []}
        ch["lines"].append(line)

    # 频道内排序 + 发布名次（按实测码率降序，与 build_subs 排序口径一致）
    items = []
    for ch in chans.values():
        lines = ch["lines"]
        lines.sort(key=lambda l: (not l["ok"], -(l["mbps"] if l["mbps"] is not None else -1),
                                    -(l["last"] or 0)))
        rank = 0
        for l in lines:
            if l["ok"]:
                rank += 1
                l["rank"] = rank if rank <= LINES_PER_CH else 0
            else:
                l["rank"] = 0
        ok_n = sum(1 for l in lines if l["ok"])
        last = max([l["last"] for l in lines] or [0])
        up = ch["n"].upper()
        if ok_n > 0:
            state = "ok"
        elif all(l["dead"] for l in lines):
            state = "dead_gw"
        elif last <= 0:
            state = "never"
        else:
            state = "stale"
        items.append({
            "n": ch["n"], "g": ch["g"], "p": ch["p"],
            "total": len(lines), "ok_n": ok_n, "pub_n": min(ok_n, LINES_PER_CH),
            "dec_n": sum(1 for l in lines if l["dec"] is True),
            "dec_no": sum(1 for l in lines if l["dec"] is False),
            "live_n": sum(1 for l in lines if l["live"]),
            "alive_n": sum(1 for l in lines if not l["dead"]),
            "state": state,
            "last": round(last, 1),
            "age": round((now - last) / 60.0, 1) if last > 0 else None,
            "uhd": ("4K" in up or "8K" in up or "HEVC" in up),
            "hosts": len({l["h"] for l in lines}),
            "lines": lines,
        })

    all_lines = [l for it in items for l in it["lines"]]
    stale_mode = live_at > 0 and (now - live_at) > FRESH_MIN * 60
    summary = {
        "channels": len(items),
        "lines": len(all_lines),
        "ok_lines": sum(1 for l in all_lines if l["ok"]),
        "live_lines": sum(1 for l in all_lines if l["live"]),
        "uhd_lines": sum(len(it["lines"]) for it in items if it["uhd"]),
        "dead_gw_lines": sum(1 for l in all_lines if l["dead"]),
        "alive_gw_lines": sum(1 for l in all_lines if not l["dead"]),
        "index_hosts": len({l["h"] for l in all_lines}),
        "dead_index_hosts": len({l["h"] for l in all_lines if l["dead"]}),
        "never_lines": sum(1 for l in all_lines if l["last"] <= 0),
        "stale_lines": sum(1 for l in all_lines if l["last"] > 0 and (l["age"] or 999) > FRESH_MIN),
        "dec_ok": sum(1 for l in all_lines if l["dec"] is True and l["dec_src"] == "scan"),
        "dec_no": sum(1 for l in all_lines if l["dec"] is False and l["dec_src"] == "scan"),
        "dec_unknown": sum(1 for l in all_lines if l["dec"] is None),
        "dec_old": sum(1 for l in all_lines if l["dec_src"] == "old"),
        "mbps_ok": sum(1 for l in all_lines if (l["mbps"] or 0) >= GOOD_MBPS),
        "mbps_low": sum(1 for l in all_lines if 0 < (l["mbps"] or 0) < LOW_MBPS),
        "mbps_unknown": sum(1 for l in all_lines if not l["mbps"]),
        "channels_ok": sum(1 for it in items if it["ok_n"] > 0),
        "channels_dead": sum(1 for it in items if it["ok_n"] == 0),
        "channels_dead_gw": sum(1 for it in items if it["state"] == "dead_gw"),
        "channels_never": sum(1 for it in items if it["state"] == "never"),
        "channels_single": sum(1 for it in items if it["total"] == 1),
        "hosts": len({l["h"] for l in all_lines}),
        "dead_hosts": len(dead),
        "lines_per_ch": LINES_PER_CH,
        "fresh_min": FRESH_MIN,
        "good_mbps": GOOD_MBPS,
        "generated_at": idx.get("generated_at"),
        "index_at": _bjt(_mtime("mcast_index.json")),
        "state_at": _bjt(state_at),
        "live_at": _bjt(live_at),
        "live_count": len(live_set),
        "sub_at": _bjt(sub_ts),
        "sub_name": sub_name,
        "stale_mode": stale_mode,
        "stale_hint": ("距最近一轮验流已 %s，处于夜间停跑窗口，订阅沿用 %s 批次"
                       % (_hm((now - live_at) / 60.0), _bjt(sub_ts) or "上一轮")
                       if stale_mode else ""),
        "built_at": datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"),
    }
    return {"items": items, "summary": summary}


def _hm(mins):
    """把分钟数说成人话：1.5h / 23 分钟。"""
    try:
        m = float(mins)
    except Exception:
        return "—"
    if m < 1:
        return "刚刚"
    if m < 60:
        return "%d 分钟" % round(m)
    if m < 1440:
        return "%.1f 小时" % (m / 60.0)
    return "%.1f 天" % (m / 1440.0)


def _cached():
    sig = _sig()
    with _LOCK:
        if _CACHE["payload"] is not None and _CACHE["sig"] == sig:
            return _CACHE["payload"]
    data = _build()
    with _LOCK:
        _CACHE.update(sig=sig, payload=data)
    return data


def build(qs=None):
    """qs: {q, filter, sort, page, size}"""
    qs = qs or {}
    data = _cached()
    items = data["items"]

    q = str(qs.get("q") or "").strip().lower()
    if q:
        items = [it for it in items
                 if q in it["n"].lower() or q in (it["g"] or "").lower()
                 or any(q in l["u"].lower() for l in it["lines"])]

    flt = str(qs.get("filter") or "all")
    if flt == "ok":
        items = [it for it in items if it["ok_n"] > 0]
    elif flt == "dead":
        items = [it for it in items if it["ok_n"] == 0]
    elif flt == "single":
        items = [it for it in items if it["total"] == 1]
    elif flt == "uhd":
        items = [it for it in items if it["uhd"]]
    elif flt == "stale":
        items = [it for it in items if not it["last"] or (it["age"] or 9999) > FRESH_MIN]
    elif flt == "nodec":
        items = [it for it in items if it["dec_n"] == 0 and it["ok_n"] > 0]

    sort = str(qs.get("sort") or "issues")
    if sort == "name":
        items.sort(key=lambda x: x["n"])
    elif sort == "lines":
        items.sort(key=lambda x: (-x["total"], x["n"]))
    elif sort == "recent":
        items.sort(key=lambda x: (-(x["last"] or 0), x["n"]))
    else:  # issues：可发线路越少越靠前，再按最后验通时间升序（旧的先看）
        items.sort(key=lambda x: (x["ok_n"], x["last"] or 0, x["n"]))

    try:
        size = max(1, min(int(qs.get("size") or 20), 100))
    except Exception:
        size = 20
    try:
        page = max(1, int(qs.get("page") or 1))
    except Exception:
        page = 1
    total = len(items)
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    chunk = items[(page - 1) * size: page * size]

    return {
        "ok": True,
        "summary": data["summary"],
        "total": total,
        "page": page,
        "pages": pages,
        "size": size,
        "filter": flt,
        "sort": sort,
        "q": qs.get("q") or "",
        "items": chunk,
    }


if __name__ == "__main__":
    import sys
    d = build({"size": int(sys.argv[1]) if len(sys.argv) > 1 else 3})
    print(json.dumps(d["summary"], ensure_ascii=False, indent=1))
    for it in d["items"][:2]:
        print(it["n"], it["total"], "线路 / 可发", it["ok_n"])
        for l in it["lines"][:3]:
            print("   ", l["why"], l["h"], l["age"], l["dec"], l["mbps"])
