#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网关发现 —— 从已知网关的邻居网段里找同型号的机器（udpxy / msd_lite）。

为什么不全网扫：阿里云对端口扫描零容忍，扫全网基本等于请自己封号。
已知网关几乎都按运营商/地市聚在一起，扫它所在 /28 或 /24 命中率高得多，
量也小两个数量级。

指纹判定：GET /status 返回 200 且正文含 udpxy / msd_lite / rtp2httpd。

用法：
  python3 discover.py --seeds 5 --bits 28          # 拿前 5 个已知网关做邻居探测（安全）
  python3 discover.py --seeds 5 --bits 24          # 扫整个 C 段（254×5，注意频率）
  python3 discover.py --ports 4022,8080 --dry-run  # 只看会扫多少地址
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

INDEX = Path("/opt/mcast-api/data/mcast_index.json")
OUT = Path("/opt/mcast-api/data/discovered.json")
BJT = timezone(timedelta(hours=8))
DEFAULT_PORTS = [4022, 8080, 9981, 9000, 8500, 8081, 5140]
FP = (b"udpxy", b"msd_lite", b"msd", b"rtp2httpd")


def log(m):
    print(f"[{datetime.now(BJT):%H:%M:%S}] {m}", flush=True)


def seeds_from_index(limit: int) -> list[tuple[str, int]]:
    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    out = []
    for n in idx.get("nodes") or []:
        if (n.get("t") or "multicast") != "multicast":
            continue
        h = n.get("h") or ""
        host, _, port = h.rpartition(":")
        if not host or not port.isdigit():
            continue
        try:
            ipaddress.ip_address(host)
        except ValueError:
            continue          # 域名网关没法做邻居探测
        out.append((host, int(port)))
        if len(out) >= limit:
            break
    return out


async def probe(ip: str, port: int, sem, timeout: float) -> dict | None:
    async with sem:
        try:
            rd, wr = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=timeout)
            wr.write(f"GET /status HTTP/1.1\r\nHost: {ip}:{port}\r\n"
                     "User-Agent: curl/8\r\nConnection: close\r\n\r\n".encode())
            await asyncio.wait_for(wr.drain(), timeout=timeout)
            buf = b""
            while len(buf) < 4096:
                c = await asyncio.wait_for(rd.read(4096), timeout=timeout)
                if not c:
                    break
                buf += c
            wr.close()
            if not buf.startswith(b"HTTP/1.") or b" 200 " not in buf.split(b"\r\n")[0]:
                return None
            low = buf.lower()
            kind = next((fp.decode() for fp in FP if fp in low), None)
            return {"h": f"{ip}:{port}", "kind": kind} if kind else None
        except Exception:
            return None


async def run(args):
    seeds = seeds_from_index(args.seeds)
    if not seeds:
        log("没有可用的种子网关（没有纯 IP 的）")
        return
    log(f"种子 {len(seeds)} 个：{', '.join(f'{i}:{p}' for i, p in seeds[:5])}")

    targets: list[tuple[str, int]] = []
    for host, port in seeds:
        net = ipaddress.ip_network(f"{host}/{args.bits}", strict=False)
        for ip in net.hosts():
            if str(ip) == host:
                continue
            for p in ([port] if not args.all_ports else args.ports):
                targets.append((str(ip), p))
    targets = targets[: args.max_targets]
    log(f"待探测 {len(targets)} 个 ip:port（{args.bits} 位网段 × {len(seeds)} 种子）")
    if args.dry_run:
        return

    sem = asyncio.Semaphore(args.workers)
    t0 = time.time()
    hits: list[dict] = []
    done = 0
    batch = args.batch

    for i in range(0, len(targets), batch):
        chunk = targets[i:i + batch]
        res = await asyncio.gather(*(probe(ip, p, sem, args.timeout) for ip, p in chunk))
        hits += [r for r in res if r]
        done += len(chunk)
        log(f"  {done}/{len(targets)}  命中 {len(hits)}  {done / max(time.time() - t0, .01):.0f} 个/秒")
        await asyncio.sleep(args.pause)

    old = []
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            old = []
    known = {x["h"] for x in old}
    fresh = [h for h in hits if h["h"] not in known]
    for h in fresh:
        h["found_at"] = datetime.now(BJT).isoformat(timespec="seconds")
    OUT.write_text(json.dumps(old + fresh, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"命中 {len(hits)} 台，新增 {len(fresh)} 台 -> {OUT}")
    for h in fresh[:10]:
        log(f"  {h['h']}  {h['kind']}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=5, help="用几个已知网关做种子")
    ap.add_argument("--bits", type=int, default=28, help="网段位数，28=16 个地址，24=254 个")
    ap.add_argument("--ports", default=",".join(map(str, DEFAULT_PORTS)))
    ap.add_argument("--all-ports", action="store_true", help="对每个 IP 试全部端口（慢）")
    ap.add_argument("--max-targets", type=int, default=4000)
    ap.add_argument("--workers", type=int, default=30)
    ap.add_argument("--timeout", type=float, default=1.5)
    ap.add_argument("--batch", type=int, default=200)
    ap.add_argument("--pause", type=float, default=0.4, help="每批之间歇几秒，避免被判定为扫描")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    args.ports = [int(x) for x in args.ports.split(",") if x.strip()]
    asyncio.run(run(args))
