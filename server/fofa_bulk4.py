#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FOFA 批量挖网关 v4 —— 最后一次运行（key 到期前）。

相对 v3 的改动：
  1) /status 验证失败的也写进 hosts_seen（tries+1 / try_at），下次不再白验；
  2) 验证阶段每 3000 台落一次 seen，避免中途被杀丢进度；
  3) 入库后自动重建订阅（可选 --rebuild）。

用法：
  python3 fofa_bulk4.py                 # 全流程
  python3 fofa_bulk4.py --collect-only  # 只拉候选
"""
import argparse, base64, json, subprocess, sys, time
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
    ap.add_argument("--parse-limit", type=int, default=400)
    ap.add_argument("--workers", type=int, default=300)
    ap.add_argument("--parsers", type=int, default=16)
    a = ap.parse_args()

    global QUERIES
    qf = Path("/opt/mcast-api/data/fofa_queries2.json")
    if not qf.exists():
        qf = Path("/opt/mcast-api/data/fofa_queries.json")
    if qf.exists():
        try:
            QUERIES = [(x[0], x[1], int(x[2])) for x in json.loads(qf.read_text(encoding="utf-8"))]
            log("使用切片 %s：%d 个" % (qf.name, len(QUERIES)))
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

    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    known = {n["h"] for n in idx.get("nodes") or []}
    seen = load_seen()
    fresh = [h for h in all_hosts if h not in known and worth_trying(h, seen)]
    log("排除已入库 %d 台 / 已试过 %d 台，待验证 %d 台" %
        (len([h for h in all_hosts if h in known]),
         len(all_hosts) - len(fresh) - len([h for h in all_hosts if h in known]), len(fresh)))
    if not fresh:
        return

    # /status 验证：失败的也记账，避免下次重复白验
    t0 = time.time()
    oks = []
    fails = 0
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(status_ok, h): h for h in fresh}
        for i, f in enumerate(as_completed(futs), 1):
            h = futs[f]
            try:
                good = f.result()
            except Exception:
                good = False
            if good:
                oks.append(h)
            else:
                v = seen.setdefault(h, {"tries": 0})
                v["tries"] = v.get("tries", 0) + 1
                v["try_at"] = time.time()
                fails += 1
            if i % 3000 == 0:
                save_seen(seen)
                log("  验证 %d/%d，通过 %d，用时 %.0fs" % (i, len(fresh), len(oks), time.time() - t0))
    save_seen(seen)
    log("  /status 通过 %d 台 / 失败 %d 台（%.0fs）" % (len(oks), fails, time.time() - t0))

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
    log("完成：新增 %d 台；索引 %d 台 / %d 频道 / %d 条" %
        (got, out["stats"]["nodes"], out["stats"]["channels"], out["stats"]["streams"]))

    if got:
        log("重建订阅…")
        try:
            r = subprocess.run([sys.executable, "/opt/mcast-api/build_subs.py"],
                               capture_output=True, text=True, timeout=1800)
            log("build_subs rc=%s %s" % (r.returncode, (r.stdout or "")[-500:]))
        except Exception as e:  # noqa: BLE001
            log("build_subs 失败 %s" % str(e)[:200])


if __name__ == "__main__":
    main()
