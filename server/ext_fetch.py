#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每天自动抓取 809899 全量网关，并入本站外部库。

关键发现：keyword 传空字符串时，上游直接返回**全部**网关（实测 80 台 / 17,026 频道），
不需要拿一堆频道名去猜关键词。所以一次请求就能同步完。
"""
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

EXT = Path("/opt/mcast-api/data/ext_index.json")
URL = "https://api.809899.xyz/extract_multicast"
HDR = {"X-App-Auth": "iptv-tools-official-v1", "User-Agent": "Mozilla/5.0"}


def log(m):
    print(f"[{time.strftime('%m-%d %H:%M')}] {m}", flush=True)


def main():
    t0 = time.time()
    try:
        r = requests.get(URL, params={"keyword": ""}, headers=HDR, timeout=40)
        data = r.json()
    except Exception as e:
        log(f"上游失败 {type(e).__name__}")
        return
    results = data.get("results") or []
    log(f"上游返回 {len(results)} 台")

    try:
        ext = json.loads(EXT.read_text(encoding="utf-8"))
    except Exception:
        ext = {"nodes": [], "channels": [], "updated": ""}

    old_hosts = {n.get("h") for n in ext.get("nodes") or []}
    keep_nodes = {n.get("h"): n for n in ext.get("nodes") or []}
    keep_rows: dict[str, list] = {}
    for c in ext.get("channels") or []:
        keep_rows.setdefault(c.get("h"), []).append(c)

    added = updated = 0
    for n in results:
        chans = n.get("channels") or []
        ip = str(n.get("ip") or "").strip()
        if not ip or not chans:
            continue
        try:
            port = str(urlsplit(chans[0].get("url") or "").port or "")
        except Exception:
            port = ""
        if not port:
            continue
        h = f"{ip}:{port}"
        region = n.get("region") or ""
        rows = [{"h": h, "n": (c.get("name") or "").strip(),
                 "u": (c.get("url") or "").strip(), "g": region}
                for c in chans if c.get("url") and c.get("name")]
        keep_rows[h] = rows
        if h in old_hosts:
            updated += 1
        else:
            added += 1
        keep_nodes[h] = {"h": h, "region": region, "c": len(rows), "t": "multicast",
                         "added": (keep_nodes.get(h) or {}).get("added") or time.strftime("%Y-%m-%d %H:%M")}

    ext["nodes"] = list(keep_nodes.values())
    ext["channels"] = [c for rows in keep_rows.values() for c in rows]
    ext["updated"] = time.strftime("%Y-%m-%d %H:%M")
    EXT.write_text(json.dumps(ext, ensure_ascii=False), encoding="utf-8")
    log(f"新增 {added} 台 / 更新 {updated} 台；外部库共 {len(ext['nodes'])} 台 / {len(ext['channels'])} 条"
        f"，耗时 {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
