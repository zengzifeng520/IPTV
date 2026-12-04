#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验酒店源 / 港澳台 / 国际源（HTTP/HLS 直连），只保留能拉到的。

与 verify_fast.py 的区别：这里的地址多数没有显式端口（https 域名），
且是 m3u8/HLS，只验证「能连上且返回 200 + 有数据」。

用法：
  python3 verify_extra.py --workers 300 --timeout 4
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from ratelimit import VB  # 验流限速
from urllib.parse import urlsplit

EXTRA = Path(os.environ.get("MCAST_EXTRA", "/opt/mcast-api/data/mcast_extra.json"))
UA = b"VLC/3.0"
URL_RE = re.compile(r"^https?://([^/]+)(/.*)?$")


def parse(u: str):
    m = URL_RE.match(u)
    if not m:
        return None
    netloc, path = m.group(1), m.group(2) or "/"
    if netloc.startswith("["):
        host, _, port = netloc.partition("]")
        host = host.lstrip("[")
        port = port.lstrip(":")
    elif ":" in netloc:
        host, _, port = netloc.rpartition(":")
    else:
        host, port = netloc, ""
    scheme = "https" if u.startswith("https") else "http"
    try:
        p = int(port) if port else (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return scheme, host, p, path


async def check(url: str, timeout: float, sem: asyncio.Semaphore) -> bool:
    got = parse(url)
    if not got:
        return False
    scheme, host, port, path = got
    async with sem:
        w = None
        try:
            kw = {"ssl": None, "server_hostname": host} if scheme == "https" else {}
            if scheme == "https":
                import ssl
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                kw = {"ssl": ctx, "server_hostname": host}
            reader, w = await asyncio.wait_for(asyncio.open_connection(host, port, **kw), timeout=timeout)
            req = (f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {UA.decode()}\r\n"
                   "Accept: */*\r\nConnection: close\r\n\r\n").encode()
            w.write(req)
            await asyncio.wait_for(w.drain(), timeout=timeout)
            buf = b""
            while len(buf) < 1024:
                c = await asyncio.wait_for(reader.read(2048), timeout=timeout)
                if not c:
                    break
                await VB.take(len(c))          # 全体验流共享 64Mbps 上限
                buf += c
            if not buf.startswith(b"HTTP/1."):
                return False
            first = buf.split(b"\r\n", 1)[0]
            return b" 200 " in first or b" 206 " in first
        except Exception:
            return False
        finally:
            if w:
                try:
                    w.close()
                except Exception:
                    pass


def log(m):
    print(m, flush=True)


async def run(urls, workers, timeout):
    sem = asyncio.Semaphore(workers)
    ok = {}
    done = 0
    t0 = time.time()

    async def one(u):
        nonlocal done
        r = await check(u, timeout, sem)
        done += 1
        if r:
            ok[u] = True
        if done % 500 == 0:
            log(f"  {done}/{len(urls)}  活 {len(ok)}  {done / max(time.time() - t0, .01):.0f} 条/秒")

    await asyncio.gather(*(one(u) for u in urls))
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=300)
    ap.add_argument("--timeout", type=float, default=4.0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    d = json.loads(EXTRA.read_text(encoding="utf-8"))
    chans = d.get("channels") or []
    urls = [c["u"] for c in chans]
    log(f"待验 {len(urls)} 条（酒店/港澳台/国际），并发 {args.workers}")
    t0 = time.time()
    ok = asyncio.run(run(urls, args.workers, args.timeout))
    log(f"完成 {len(ok)}/{len(urls)} 可播（{len(ok) / max(len(urls), 1):.0%}），{time.time() - t0:.0f}s")
    if args.dry_run:
        return

    kept = [c for c in chans if c["u"] in ok]
    by_host: dict[str, int] = {}
    for c in kept:
        by_host[c["h"]] = by_host.get(c["h"], 0) + 1

    nodes = []
    for n in d.get("nodes") or []:
        c = by_host.get(n["h"])
        if c:
            nodes.append({**n, "c": c})
    types: dict[str, int] = {}
    for c in kept:
        types[c.get("t", "hotel")] = types.get(c.get("t", "hotel"), 0) + 1

    # 回写状态，让酒店/国际源也有「存活 N 天 / 暂时失效」
    try:
        STATE = Path("/opt/mcast-api/data/nodes_state.json")
        st = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
        from datetime import date, datetime
        now = datetime.now()
        stamp = now.strftime("%Y-%m-%d %H:%M")
        alive_hosts = {c["h"] for c in kept}
        all_hosts = {c["h"] for c in chans}
        for h in all_hosts:
            v = st.setdefault(h, {"first_seen": None, "last_ok": None, "fails": 0, "days": 0})
            if h in alive_hosts:
                v.setdefault("first_seen", None)
                v["last_ok"] = now.isoformat(timespec="seconds")
                v["fails"] = 0
                try:
                    v["days"] = (date.today() - date.fromisoformat(str(v["first_seen"])[:10])).days + 1
                except Exception:
                    v["days"] = 1
            else:
                v["fails"] = v.get("fails", 0) + 1
        STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"状态已回写 {len(all_hosts)} 台")
    except Exception as e:  # noqa: BLE001
        log(f"状态回写失败 {type(e).__name__}")

    out = {"generated_at": d.get("generated_at"),
           "stats": {"nodes": len(nodes), "channels": len({c["n"] for c in kept}),
                     "streams": len(kept), "types": types},
           "nodes": nodes, "channels": kept}
    tmp = EXTRA.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, EXTRA)
    log(f"已写入 {EXTRA}  {EXTRA.stat().st_size / 1024 / 1024:.2f} MB  {out['stats']}")


if __name__ == "__main__":
    main()
