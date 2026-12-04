#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按省份补缺口：对还没覆盖的省份定向查 Quake，探活 + 解析，合并进索引。

用法：python3 fill_provinces.py --provinces 江西,海南,贵州 --per 6
"""
import argparse, json, re, sys, time, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import requests

sys.path.insert(0, "/opt/mcast-api")
from refresh import build, save

INDEX = Path("/opt/mcast-api/data/mcast_index.json")
TOKEN = Path("/opt/mcast-api/.quake_token")
CQ = "https://iptv.cqshushu.com/"
BJT = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126"


def log(m): print(f"[{datetime.now(BJT):%H:%M:%S}] {m}", flush=True)


def quake(prov: str, pages: int = 3, size: int = 100):
    tok = TOKEN.read_text().strip()
    q = f'app:"udpxy" AND country_cn:"中国" AND province_cn:"{prov}"'
    out = []
    for p in range(pages):
        try:
            r = requests.post("https://quake.360.net/api/v3/search/quake_service", timeout=40,
                headers={"X-QuakeToken": tok, "Content-Type": "application/json"},
                json={"query": q, "start": p * size, "size": size,
                      "ignore_cache": True, "include": ["ip", "port"]})
            d = r.json(); data = d.get("data") or []
            out += [f"{x['ip']}:{x['port']}" for x in data]
            if not data: break
        except Exception as e:
            log(f"  quake 失败 {type(e).__name__}")
        time.sleep(10)
    return list(dict.fromkeys(out))


def status_ok(h):
    try:
        r = requests.get(f"http://{h}/status", timeout=4, headers={"User-Agent": "curl/8"})
        return r.status_code == 200 and b"udpxy" in r.content[:3000].lower()
    except Exception:
        return False


def fetch_channels(h):
    url = f"{CQ}?{urllib.parse.urlencode({'s': h, 't': 'multicast', 'channels': '1', 'format': 'm3u'})}"
    for i in range(3):
        try:
            r = requests.get(url, timeout=45, headers={"User-Agent": UA})
            if r.status_code == 429:
                time.sleep(12 * (i + 1)); continue
            text = r.text; break
        except Exception:
            time.sleep(3)
    else:
        return None
    chans, group, pending = [], "", None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            m = re.match(r"^#EXTINF:-?\d+(.*),(.*)$", line)
            if not m: continue
            g = re.search(r'group-title="([^"]*)"', m.group(1))
            if g: group = g.group(1)
            pending = m.group(2).strip()
        elif line.startswith("http") and pending:
            chans.append({"n": pending, "u": line, "g": group}); pending = None
    return chans or None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--provinces", required=True)
    ap.add_argument("--per", type=int, default=6)
    args = ap.parse_args()

    idx = json.loads(INDEX.read_text())
    meta = {n["h"]: n for n in idx.get("nodes") or []}
    books = []
    for h, n in meta.items():
        chans = [{"n": c.get("n"), "u": c.get("u"), "g": c.get("g")}
                 for c in idx.get("channels") or [] if c.get("h") == h]
        if chans:
            books.append({"h": h, "p": n.get("pn") or "未知", "isp": n.get("isp") or "", "channels": chans})

    for prov in [x.strip() for x in args.provinces.split(",") if x.strip()]:
        log(f"=== {prov}")
        cands = quake(prov, pages=3)
        log(f"  Quake 候选 {len(cands)} 台")
        if not cands: continue
        with ThreadPoolExecutor(60) as ex:
            oks = [h for h, ok in zip(cands, ex.map(status_ok, cands)) if ok]
        log(f"  /status 通过 {len(oks)} 台")
        got = 0
        for h in oks:
            if got >= args.per: break
            ch = fetch_channels(h)
            if not ch:
                continue
            got += 1
            books.append({"h": h, "p": prov, "isp": "", "channels": ch})
            log(f"  + {h} {len(ch)} 频道")
            time.sleep(1.2)
        log(f"  本省新增 {got} 台")

    out = build(books)
    save(out, INDEX)
    log(f"索引更新：{out['stats']['nodes']} 台 / {out['stats']['streams']} 条")


if __name__ == "__main__":
    main()
