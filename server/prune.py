#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据保留策略：只删「30 天没动静 且 连续失败 3 次以上」的网关。

删除条件同时满足：
  1. 最近一次成功验证（last_ok）或首次发现（first_seen）距今 > 30 天
  2. 连续失败次数 >= 3

失败次数怎么涨：每次清理时，状态库里存在但当前索引里已经没有的网关，
fails +1（相当于"这次探活又没通过"）。所以一台机器掉线后，
每天清理跑一次，第 3 天就会被判定删除 —— 前提是它已经 30 天没成功过。

其余保留：状态库 30 天滚动、已解析清单 30 天、备份 7 天、索引按天归档 7 天。

用法：
  python3 prune.py --dry-run   # 只统计，不删
  python3 prune.py
"""
import argparse
import gzip
import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path

DATA = Path("/opt/mcast-api/data")
STATE = DATA / "nodes_state.json"
PARSED = DATA / "cq_parsed.json"
INDEX = DATA / "mcast_index.json"
ARCH = DATA / "archive"

KEEP_STATE_DAYS = 30
KEEP_PARSED_DAYS = 30
KEEP_BAK_DAYS = 7
FAILS_TO_DROP = 3


def log(m):
    print(f"[{datetime.now():%H:%M:%S}] {m}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    live = set()
    try:
        idx = json.loads(INDEX.read_text())
        live = {n["h"] for n in idx.get("nodes") or []}
    except Exception:
        pass
    log(f"当前索引 {len(live)} 台")

    # 1) 状态库：先给"已消失"的机器记一次失败
    if STATE.exists():
        st = json.loads(STATE.read_text())
        before = len(st)
        bumped = 0
        for h, v in st.items():
            if h not in live:
                v["fails"] = v.get("fails", 0) + 1
                bumped += 1
        cutoff = date.today() - timedelta(days=KEEP_STATE_DAYS)
        keep, dropped_old, dropped_fails = {}, [], []
        for h, v in st.items():
            lo = str(v.get("last_ok") or "")[:10]
            fs = str(v.get("first_seen") or "")[:10]
            ref = max([x for x in (lo, fs) if x] or ["1970-01-01"])
            try:
                stale = date.fromisoformat(ref) < cutoff
            except Exception:
                stale = False
            fails = v.get("fails", 0)
            if stale and fails >= FAILS_TO_DROP:
                dropped_old.append(h)
                continue
            keep[h] = v
        log(f"状态库 {before} 台 → 记失败 {bumped} 台 → 保留 {len(keep)} 台")
        log(f"  删除（30 天没动静 + 失败≥3）: {len(dropped_old)} 台")
        for h in dropped_old[:5]:
            log(f"    - {h}  fails={st[h].get('fails')}  last_ok={st[h].get('last_ok')}")
        if not args.dry_run:
            STATE.write_text(json.dumps(keep, ensure_ascii=False, indent=1))

    # 2) 已解析清单
    if PARSED.exists():
        raw = json.loads(PARSED.read_text())
        cutoff = (date.today() - timedelta(days=KEEP_PARSED_DAYS)).isoformat()
        if isinstance(raw, dict):
            keep_p = {h: d for h, d in raw.items() if str(d) >= cutoff}
        else:
            mtime = date.fromtimestamp(PARSED.stat().st_mtime).isoformat()
            keep_p = {h: mtime for h in raw}
        log(f"已解析清单 {len(raw)} → {len(keep_p)} 条")
        if not args.dry_run:
            PARSED.write_text(json.dumps(keep_p, ensure_ascii=False))

    # 3) 旧备份
    n = 0
    for f in DATA.glob("*.bak*"):
        if time.time() - f.stat().st_mtime > KEEP_BAK_DAYS * 86400:
            if not args.dry_run:
                f.unlink()
            n += 1
    log(f"清理旧备份 {n} 个")

    # 4) 索引按天归档，留 7 天
    if not args.dry_run and INDEX.exists():
        ARCH.mkdir(exist_ok=True)
        dst = ARCH / f"index-{date.today().isoformat()}.json.gz"
        if not dst.exists():
            dst.write_bytes(gzip.compress(INDEX.read_bytes(), 6))
        for f in ARCH.glob("index-*.json.gz"):
            try:
                if (date.today() - date.fromisoformat(f.name[6:16])).days > 7:
                    f.unlink()
            except Exception:
                pass
    log(f"索引归档 {len(list(ARCH.glob('*.gz'))) if ARCH.exists() else 0} 份")


if __name__ == "__main__":
    main()
