#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""智能采集：按切片轮转，谁产出高就多跑谁。

切片 = 一条 Quake 查询（端口 / 省份 / 综合）。每个切片独立游标、独立统计。
每轮按「历史命中率 × 新鲜度」打分，挑分最高的跑；从没跑过的切片优先探索。

跑完把结果写回 slice_stats.json，下一轮据此调权——系统自己学该往哪挖。
"""
import argparse, json, sys, time, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, "/opt/mcast-api")
from refresh import build, save
from quake_harvest import quake_pages, status_ok, fetch_channels, load_seen, save_seen, worth_trying

INDEX = Path("/opt/mcast-api/data/mcast_index.json")
STATS = Path("/opt/mcast-api/data/slice_stats.json")
BJT = timezone(timedelta(hours=8))
COOLDOWN_H = 2.0        # 同一片至少隔 2 小时

PORTS = ["8888", "4000", "4022", "8000", "9000", "6001", "8080", "9003", "5140", "5555", "8188", "5000"]
PROVS = ["广东", "江苏", "浙江", "山东", "河南", "四川", "湖北", "湖南", "福建", "河北"]


def log(m):
    print(f"[{datetime.now(BJT):%H:%M:%S}] {m}", flush=True)


def slices():
    out = [{"id": "all", "q": 'app:"udpxy" AND country_cn:"中国"' , "label": "综合"},
           {"id": "resp", "q": 'response:"udpxy" AND country_cn:"中国"',
            "label": "横幅响应"},
           {"id": "resp_gd", "q": 'response:"udpxy" AND province_cn:"广东"',
            "label": "横幅-广东"}]
    # 纯端口切片实测 [0/100] 通过，全部是误报，不再使用

    for p in PROVS:
        out.append({"id": f"prov{p}", "q": f'app:"udpxy" AND country_cn:"中国" AND province_cn:"{p}"',
                    "label": f"省份 {p}"})
    # 2026-11-27 停用「省份 × 端口」切片：实测 80 个组合绝大多数返回 0 条，
    # 白耗 90 分/页的配额。省份级查询成功率 15%~45%，改由 score() 按命中率轮转。
    return out


def score(st, now):
    """没跑过的最优先；跑过的按命中率排，越久没跑加分。"""
    if not st or st.get("runs", 0) == 0:
        return 1e6
    parsed = max(st.get("parsed", 1), 1)
    rate = st.get("success", 0) / parsed
    idle = (now - st.get("last", 0)) / 3600
    if idle < COOLDOWN_H:
        return -1e9
    return rate * 100 + min(idle / 24, 1.0) * 5


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=2)
    ap.add_argument("--parse-limit", type=int, default=100)
    ap.add_argument("--force", default="", help="强制跑某个切片 id")
    ap.add_argument("--source", default="quake", choices=["quake", "fofa"],
                    help="候选来源：quake（默认）或 fofa（读 fofa_relay.json）")
    ap.add_argument("--explore", action="store_true",
                    help="探索模式：优先跑从没跑过的切片，直到 91 个都试一遍")
    args = ap.parse_args()

    stats = {}
    if STATS.exists():
        try:
            stats = json.loads(STATS.read_text(encoding="utf-8"))
        except Exception:
            stats = {}

    now = time.time()
    cands = slices()
    if args.force:
        pick = next((s for s in cands if s["id"] == args.force), cands[0])
    elif args.explore:
        # 先跑没跑过的（按表顺序），跑完再按最久未跑的
        order = {s["id"]: i for i, s in enumerate(cands)}
        pick = min(cands, key=lambda s: (stats.get(s["id"], {}).get("runs", 0),
                                         stats.get(s["id"], {}).get("last", 0),
                                         order[s["id"]]))
        done = sum(1 for s in cands if stats.get(s["id"], {}).get("runs", 0))
        log(f"探索进度 {done}/{len(cands)}")
    else:
        pick = max(cands, key=lambda s: score(stats.get(s["id"]), now))
    log(f"本轮切片：{pick['label']}（{pick['id']}）")

    if args.source == "fofa":
        from fofa_harvest import fofa_pages
        hosts = fofa_pages(args.pages, cursor_key="fofa_all")
    else:
        hosts = quake_pages(args.pages, query=pick["q"], cursor_key=pick["id"])
    log(f"  候选 {len(hosts)} 台")
    if not hosts:
        stats.setdefault(pick["id"], {})["last"] = now
        STATS.write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
        return

    seen = load_seen()
    fresh = [h for h in hosts if worth_trying(h, seen)]
    log(f"  去重后 {len(fresh)} 台（拦下 {len(hosts) - len(fresh)} 台）")
    if not fresh:
        stats.setdefault(pick["id"], {})["last"] = now
        STATS.write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
        return

    with ThreadPoolExecutor(60) as ex:
        oks = [h for h, ok in zip(fresh, ex.map(status_ok, fresh)) if ok]
    log(f"  /status 通过 {len(oks)} 台")

    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    books = []
    for n in idx.get("nodes") or []:
        chans = [{"n": c.get("n"), "u": c.get("u"), "g": c.get("g")}
                 for c in idx.get("channels") or [] if c.get("h") == n["h"]]
        if chans:
            books.append({"h": n["h"], "p": n.get("pn") or "未知", "isp": n.get("isp") or "", "channels": chans})

    got, tried = 0, 0
    for h in oks[: args.parse_limit]:
        tried += 1
        ch = fetch_channels(h)
        v = seen.setdefault(h, {"tries": 0})
        v["try_at"] = time.time()
        v["tries"] = v.get("tries", 0) + 1
        if not ch:
            time.sleep(1.2)
            continue
        if len(ch) <= 2:
            # 只有一两个频道的多为个人搭的单源转发，域名一换就死，不进索引
            log(f"    - {h} 仅 {len(ch)} 频道，判为单源跳过")
            time.sleep(1.2)
            continue
        got += 1
        v["ok_at"] = time.time()
        prov = pick["label"].replace("省份 ", "") if pick["id"].startswith("prov") else ""
        books.append({"h": h, "p": prov or "未知", "isp": "", "channels": ch})
        log(f"    + {h} {len(ch)} 频道")
        time.sleep(1.2)

    save_seen(seen)
    out = build(books)
    save(out, INDEX)

    s = stats.setdefault(pick["id"], {})
    s["runs"] = s.get("runs", 0) + 1
    s["parsed"] = s.get("parsed", 0) + tried
    s["success"] = s.get("success", 0) + got
    s["last"] = now
    STATS.write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    rate = got / tried * 100 if tried else 0
    log(f"  本片：解析 {tried} 台，成功 {got} 台（{rate:.0f}%）；索引 {out['stats']['nodes']} 台")


if __name__ == "__main__":
    main()
