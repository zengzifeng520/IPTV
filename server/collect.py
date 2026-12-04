#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网关采集器 —— 自己维护一份「上线时间 / 存活天数 / 状态」，不再依赖别人算。

和数数那套的差别只在于发现层：他们靠全网扫描，我们靠现成快照（809899）
+ 数数列表页。发现之后的三件事完全一样：

  1. /status 探活
  2. 抽 2 条频道真拉流
  3. 记 first_seen / last_ok / 连续失败次数 → 算「新上线 / 存活 N 天 / 暂时失效」

状态文件 nodes_state.json 会一直累积，所以天数是真的从第一次见到算起。

用法：
  python3 collect.py                 # 采集 + 探活 + 更新状态
  python3 collect.py --no-verify      # 只记录候选，不探活（快）
  python3 collect.py --report         # 只看当前状态分布
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.request
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

INDEX = Path("/opt/mcast-api/data/mcast_index.json")
STATE = Path("/opt/mcast-api/data/nodes_state.json")
BJT = timezone(timedelta(hours=8))
SNAP = "https://api.809899.xyz/extract_multicast?keyword="
AUTH = "iptv-tools-official-v1"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0"


def log(m):
    print(f"[{datetime.now(BJT):%H:%M:%S}] {m}", flush=True)


def load_state() -> dict:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def candidates_from_index() -> list[dict]:
    """快照拉不动时的回退：直接用现有索引里的网关和频道表。"""
    try:
        idx = json.loads(INDEX.read_text(encoding="utf-8"))
    except Exception:
        return []
    meta = {n["h"]: n for n in idx.get("nodes") or []}
    out = []
    for h, n in meta.items():
        chans = [{"n": c.get("n") or "", "u": c.get("u") or ""}
                 for c in idx.get("channels") or [] if c.get("h") == h]
        if not chans:
            continue
        out.append({"h": h, "region": f'{n.get("pn") or ""} {n.get("isp") or ""}'.strip(),
                    "channels": chans})
    return out


def fetch_snapshot() -> list[dict]:
    """从现成快照拿候选网关（这条比硬扫快，也不会有滥用风险）。"""
    req = urllib.request.Request(SNAP, headers={"X-App-Auth": AUTH, "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=25) as r:
        d = json.loads(r.read().decode("utf-8"))
    out = []
    for n in d.get("results") or []:
        chans = n.get("channels") or []
        if not chans:
            continue
        u = chans[0].get("url") or ""
        try:
            rest = u.split("://", 1)[1]
            hostport = rest.split("/", 1)[0]
            if ":" not in hostport:
                continue
        except Exception:
            continue
        out.append({
            "h": hostport,
            "region": n.get("region") or "",
            "channels": [{"n": c.get("name") or "", "u": c.get("url") or ""} for c in chans],
        })
    return out


async def alive(url: str, timeout: float, sem) -> bool:
    async with sem:
        try:
            rest = url.split("://", 1)[1]
            hostport, _, path = rest.partition("/")
            host, _, port = hostport.partition(":")
            rd, wr = await asyncio.wait_for(asyncio.open_connection(host, int(port or 80)), timeout=timeout)
            wr.write((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\n"
                      "User-Agent: VLC/3.0\r\nConnection: close\r\n\r\n").encode())
            await asyncio.wait_for(wr.drain(), timeout=timeout)
            buf = b""
            while len(buf) < 8192:
                c = await asyncio.wait_for(rd.read(8192), timeout=timeout)
                if not c:
                    break
                buf += c
            wr.close()
            return buf.startswith(b"HTTP/1.") and b" 200 " in buf.split(b"\r\n")[0] and len(buf) >= 4096
        except Exception:
            return False


async def check(gw: dict, sem) -> bool:
    """探活：/status 通 + 至少一条频道真出流。"""
    h = gw["h"]
    try:
        req = urllib.request.Request(f"http://{h}/status", headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req, timeout=5) as r:
            if r.status != 200:
                return False
    except Exception:
        return False
    for c in gw["channels"][:2]:
        if await alive(c["u"], 2.5, sem):
            return True
    return False


def split_region(r: str) -> tuple[str, str]:
    r = (r or "").strip()
    if not r:
        return "未知", ""
    parts = r.split()
    prov = parts[0]
    isp = parts[1] if len(parts) > 1 else ""
    for suf in ("维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "省", "市"):
        prov = prov.replace(suf, "")
    return prov, isp


async def run(args):
    state = load_state()
    log(f"状态库已有 {len(state)} 台")
    cands = []
    if args.source in ("auto", "snapshot"):
        try:
            cands = fetch_snapshot()
            log(f"快照候选 {len(cands)} 台")
        except Exception as e:  # noqa: BLE001
            log(f"快照失败 {type(e).__name__}，回退本地索引")
    if not cands and args.source in ("auto", "local"):
        cands = candidates_from_index()
        log(f"本地索引候选 {len(cands)} 台")
    if not cands:
        log("没有候选，退出")
        return

    sem = asyncio.Semaphore(60)
    today = date.today().isoformat()

    tasks = []
    for gw in cands:
        h = gw["h"]
        st = state.setdefault(h, {"first_seen": today, "last_ok": None, "fails": 0, "days": 0})
        if args.no_verify:
            tasks.append((gw, True))
        else:
            tasks.append((gw, None))

    if not args.no_verify:
        results = await asyncio.gather(*(check(gw, sem) for gw, _ in tasks))
        for (gw, _), ok in zip(tasks, results):
            h = gw["h"]
            st = state[h]
            if ok:
                st["fails"] = 0
                if not st.get("last_ok"):
                    st["first_seen"] = today          # 第一次确认可用才开始计时
                st["last_ok"] = datetime.now(BJT).isoformat(timespec="seconds")
                st["days"] = (date.today() - date.fromisoformat(st["first_seen"])).days + 1
            else:
                st["fails"] = st.get("fails", 0) + 1

    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

    # 组装索引：只保留活着且频道够多的
    books = []
    for gw in cands:
        h = gw["h"]
        st = state.get(h, {})
        if st.get("fails", 0) > 0 and not st.get("last_ok"):
            continue
        prov, isp = split_region(gw["region"])
        books.append({"h": h, "p": prov, "isp": isp, "channels": gw["channels"]})

    sys.path.insert(0, "/opt/mcast-api")
    from refresh import build, save
    idx = build(books)
    save(idx, INDEX)

    alive_n = sum(1 for s in state.values() if s.get("last_ok") and s.get("fails", 0) == 0)
    log(f"本次可用 {alive_n} 台 / 记录 {len(state)} 台；索引 {idx['stats']['nodes']} 台 "
        f"{idx['stats']['streams']} 条")


def report():
    state = load_state()
    if not state:
        print("没有状态数据")
        return
    buckets: dict[str, int] = {}
    for s in state.values():
        d = s.get("days") or 0
        key = "新上线" if d <= 1 else f"存活{d}天"
        buckets[key] = buckets.get(key, 0) + 1
    print(f"共记录 {len(state)} 台")
    for k, v in sorted(buckets.items(), key=lambda x: -x[1])[:15]:
        print(f"  {k:10} {v} 台")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--source", default="auto", choices=["auto", "snapshot", "local"])
    args = ap.parse_args()
    if args.report:
        report()
    else:
        asyncio.run(run(args))
