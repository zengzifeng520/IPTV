#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FOFA 批量挖网关（2026-11-22，配合 1 天有效期的中转 key）。

流程：拉多个查询的候选（每页 1 万条，3.5s 限速）→ /status 验证 → 解析频道
     → 合并进 mcast_index.json（与 smart_harvest 同一套 build/save）。

用法：
  python3 fofa_bulk.py --collect-only          # 只拉候选，存 fofa_hosts.json
  python3 fofa_bulk.py --parse-limit 300       # 全流程
"""
import argparse, base64, json, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

sys.path.insert(0, "/opt/mcast-api")
from refresh import build, save                                   # noqa: E402
from quake_harvest import (status_ok, fetch_channels, load_seen,  # noqa: E402
                           save_seen, worth_trying, INDEX)

CONF = Path("/opt/mcast-api/fofa_relay.json")
HOSTS_FILE = Path("/opt/mcast-api/data/fofa_hosts.json")
QUERIES = [
    ("body", 'body="udpxy" && country="CN"', 1),
    ("header", 'header="udpxy" && country="CN"', 4),
]


def log(m):
    print("%s %s" % (time.strftime("%H:%M:%S"), m), flush=True)


def fofa(query, pages, size=10000, delay=3.5):
    conf = json.loads(CONF.read_text(encoding="utf-8"))
    base, key = conf["base"], conf["key"]
    out, seen = [], set()
    for p in range(1, pages + 1):
        params = {"key": key, "qbase64": base64.b64encode(query.encode()).decode(),
                  "size": size, "page": p, "fields": "ip,port"}
        d, ok = None, False
        for _ in range(4):
            try:
                d = requests.get(base, params=params, timeout=90).json()
                if d.get("error"):
                    log("    p%d 重试：%s" % (p, str(d.get("errmsg"))[:60]))
                    time.sleep(delay + 1)
                    continue
                ok = True
                break
            except Exception as e:  # noqa: BLE001
                log("    p%d 异常 %s" % (p, str(e)[:60]))
                time.sleep(delay + 1)
        if not ok:
            break
        rows = d.get("results") or []
        log("    p%d 取回 %d 条（库中共 %s）" % (p, len(rows), d.get("size")))
        for x in rows:
            if isinstance(x, (list, tuple)) and len(x) >= 2:
                h = "%s:%s" % (x[0], x[1])
                if h not in seen:
                    seen.add(h)
                    out.append(h)
        if len(rows) < size:
            break
        time.sleep(delay)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--collect-only", action="store_true")
    ap.add_argument("--parse-limit", type=int, default=300)
    ap.add_argument("--workers", type=int, default=300)
    ap.add_argument("--parsers", type=int, default=16)
    a = ap.parse_args()

    # 1) 收集候选（若有自定义切片文件则用它）
    global QUERIES
    qf = Path("/opt/mcast-api/data/fofa_queries.json")
    if qf.exists():
        try:
            QUERIES = [(x[0], x[1], int(x[2])) for x in json.loads(qf.read_text(encoding="utf-8"))]
            log("使用自定义切片 %d 个" % len(QUERIES))
        except Exception as e:  # noqa: BLE001
            log("切片文件解析失败 %s" % str(e)[:60])
    all_hosts = []
    for name, q, pages in QUERIES:
        log("查询 %s：%s" % (name, q))
        hs = fofa(q, pages)
        log("  %s 取到 %d 台" % (name, len(hs)))
        all_hosts += hs
    all_hosts = list(dict.fromkeys(all_hosts))
    log("候选合计去重 %d 台" % len(all_hosts))
    HOSTS_FILE.write_text(json.dumps(all_hosts, ensure_ascii=False), encoding="utf-8")
    if a.collect_only:
        return

    # 2) 去重（已在索引的成功网关、最近失败过的都跳过）
    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    known = {n["h"] for n in idx.get("nodes") or []}
    seen = load_seen()
    fresh = [h for h in all_hosts if h not in known and worth_trying(h, seen)]
    log("排除已入库 %d 台 / 已试过 %d 台，待验证 %d 台" %
        (len([h for h in all_hosts if h in known]), len(all_hosts) - len(fresh) - len([h for h in all_hosts if h in known]), len(fresh)))
    if not fresh:
        return

    # 3) /status 验证
    t0 = time.time()
    oks = []
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(status_ok, h): h for h in fresh}
        for i, f in enumerate(as_completed(futs), 1):
            try:
                if f.result():
                    oks.append(futs[f])
            except Exception:
                pass
            if i % 2000 == 0:
                log("  验证 %d/%d，通过 %d，用时 %.0fs" % (i, len(fresh), len(oks), time.time() - t0))
    log("  /status 通过 %d 台（%.0fs）" % (len(oks), time.time() - t0))

    # 4) 解析频道并入库
    books = []
    for n in idx.get("nodes") or []:
        chans = [{"n": c.get("n"), "u": c.get("u"), "g": c.get("g")}
                 for c in idx.get("channels") or [] if c.get("h") == n["h"]]
        if chans:
            books.append({"h": n["h"], "p": n.get("pn") or "未知",
                          "isp": n.get("isp") or "", "channels": chans})
    todo = oks[: a.parse_limit]
    log("解析 %d 台频道…" % len(todo))
    got = 0

    def work(h):
        return h, fetch_channels(h)

    with ThreadPoolExecutor(a.parsers) as ex:
        for i, (h, ch) in enumerate(ex.map(work, todo), 1):
            v = seen.setdefault(h, {"tries": 0})
            v["try_at"] = time.time()
            v["tries"] = v.get("tries", 0) + 1
            if ch and len(ch) > 2:
                v["ok_at"] = time.time()
                got += 1
                books.append({"h": h, "p": "FOFA", "isp": "", "channels": ch})
                log("    + %s %d 频道" % (h, len(ch)))
            elif ch is not None:
                log("    - %s 仅 %d 频道，跳过" % (h, len(ch)))
            if i % 50 == 0:
                log("  解析 %d/%d，成功 %d" % (i, len(todo), got))

    save_seen(seen)
    out = build(books)
    save(out, INDEX)
    log("完成：新增 %d 台；索引 %d 台 / %d 条" %
        (got, out["stats"]["nodes"], out["stats"]["streams"]))


if __name__ == "__main__":
    main()
