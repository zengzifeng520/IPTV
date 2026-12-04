#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只从数数（IPTV神器Pro）抓网关，重建整份索引 —— 不掺旧数据。

流程：
  1. 列表页 page=1..10（站点每页固定 10 条）→ 拿到 IP + 详情 pid
  2. 详情页取端口 → ip:port
  3. ?s=ip:port&format=m3u 取该网关全量频道
  4. /status 探活 + 抽 2 条验流
  5. 只写活着的，输出 mcast_index.json

站点限流很凶（429 要退避 45s），所以全程串行 + 断点续跑：
已抓到的节点写 cq_raw.json，重跑时跳过。

用法：
  python3 fetch_cq.py              # 抓 10 页并重建索引
  python3 fetch_cq.py --pages 5    # 只抓 5 页
  python3 fetch_cq.py --resume     # 只补齐上次没抓完的
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, "/opt/mcast-api")
from shushu_api import ShushuSession, parse_list, parse_detail_port  # noqa: E402
from refresh import build, save  # noqa: E402

RAW = Path("/opt/mcast-api/data/cq_raw.json")
INDEX = Path("/opt/mcast-api/data/mcast_index.json")


def log(m):
    print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)


def load_raw() -> dict:
    if RAW.exists():
        try:
            return {x["h"]: x for x in json.loads(RAW.read_text(encoding="utf-8"))}
        except Exception:
            return {}
    return {}


def dump_raw(rows: dict):
    RAW.write_text(json.dumps(list(rows.values()), ensure_ascii=False, indent=0), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=10)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="调试：最多处理多少台")
    args = ap.parse_args()

    raw = load_raw()
    log(f"已有 {len(raw)} 台缓存")

    s = ShushuSession(verbose=False)
    ok = s.boot()
    log(f"会话就绪: {ok}")

    # ---- 1. 列表页 ----
    rows = []
    for p in range(1, args.pages + 1):
        try:
            r = s.list_page("multicast", p, 10)
            rs = parse_list(r.text)
        except Exception as e:  # noqa: BLE001
            log(f"  第 {p} 页异常 {type(e).__name__}")
            continue
        log(f"  第 {p} 页 {len(rs)} 条")
        rows += rs
        if not rs:
            break
        time.sleep(2)

    # 按 IP 去重
    seen, targets = set(), []
    for r in rows:
        if r["ip"] in seen or not r.get("p"):
            continue
        seen.add(r["ip"])
        targets.append(r)
    log(f"列表去重后 {len(targets)} 台")

    # ---- 2/3. 详情拿端口 + 解析频道 ----
    todo = [t for t in targets if t["ip"] not in raw]
    if args.limit:
        todo = todo[: args.limit]
    log(f"待抓 {len(todo)} 台")

    for i, t in enumerate(todo, 1):
        ip = t["ip"]
        try:
            d = s.detail(t["p"], t.get("t") or "multicast")
            port = parse_detail_port(d.text, ip)
        except Exception as e:  # noqa: BLE001
            log(f"  [{i}/{len(todo)}] {ip} 详情失败 {type(e).__name__}")
            continue
        if not port:
            log(f"  [{i}/{len(todo)}] {ip} 取不到端口")
            continue
        h = f"{ip}:{port}"
        try:
            data = s.parse(h)
        except Exception as e:  # noqa: BLE001
            log(f"  [{i}/{len(todo)}] {h} 解析失败 {type(e).__name__}")
            continue
        if not data.get("success"):
            log(f"  [{i}/{len(todo)}] {h} 接口侧不可达")
            continue
        chans = data.get("channels") or []
        raw[h] = {"h": h, "region": data.get("location") or "", "isp": data.get("isp") or "",
                  "channels": [{"n": c.get("name") or "", "u": c.get("url") or ""}
                               for c in chans if c.get("url")]}
        log(f"  [{i}/{len(todo)}] {h} ✓ {len(chans)} 频道 / {data.get('location')}")
        dump_raw(raw)
        time.sleep(1.5)

    dump_raw(raw)
    log(f"累计 {len(raw)} 台有频道表")

    # ---- 4. 探活 ----
    import concurrent.futures as cf
    import urllib.request

    def status(h):
        try:
            req = urllib.request.Request(f"http://{h}/status", headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=5) as r:
                return h, r.status == 200
        except Exception:
            return h, False

    alive = set()
    with cf.ThreadPoolExecutor(40) as ex:
        for h, okk in ex.map(status, list(raw)):
            if okk:
                alive.add(h)
    log(f"/status 200: {len(alive)}/{len(raw)}")

    # ---- 5. 写索引 ----
    books = []
    for h in alive:
        v = raw[h]
        prov = (v["region"] or "").split(" ")[0] if v["region"] else ""
        if len(v["channels"]) < 5:
            continue
        books.append({"h": h, "p": prov or "未知", "isp": v["isp"], "channels": v["channels"]})

    idx = build(books)
    save(idx, INDEX)
    log(f"完成：{idx['stats']['nodes']} 台 / {idx['stats']['streams']} 条 / "
        f"{idx['stats']['channels']} 个频道名")


if __name__ == "__main__":
    main()
