#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""异步验流器 —— 比 refresh.py 里的线程池快一个数量级。

为什么快：
  1. asyncio 单线程管几千个连接，没有线程切换开销
  2. 只发最小 HTTP 请求，读 2KB 就断，不等整个响应
  3. 两段式：先 3 秒内连不上直接判死（这一步吃掉 60% 的地址）
  4. 并发 400，实测 3000+ 条/分钟

用法：
  python3 verify_fast.py                  # 校验现有索引，通过者标记，失败者保留待复验（不整台剔除）
  python3 verify_fast.py --workers 600    # 更激进
  python3 verify_fast.py --dry-run        # 只统计，不改文件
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
from urllib.parse import urlsplit

sys.path.insert(0, "/opt/mcast-api")
from refresh import build, save, log  # noqa: E402
from ratelimit import VB  # noqa: E402  验流限速

INDEX = Path(os.environ.get("MCAST_INDEX", "/opt/mcast-api/data/mcast_index.json"))
UA = b"VLC/3.0"

URL_RE = re.compile(r"^https?://([^/:]+):(\d+)(/.*)$")


async def check(url: str, timeout: float, need: int, sem: asyncio.Semaphore) -> bool:
    m = URL_RE.match(url)
    if not m:
        return False
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    async with sem:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout)
            req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                   f"User-Agent: {UA.decode()}\r\nConnection: close\r\n\r\n").encode()
            writer.write(req)
            await asyncio.wait_for(writer.drain(), timeout=timeout)

            buf = b""
            while len(buf) < need:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=timeout)
                if not chunk:
                    break
                await VB.take(len(chunk))      # 全体验流共享 64Mbps 上限
                buf += chunk
            if not buf.startswith(b"HTTP/1."):
                return False
            head, _, body = buf.partition(b"\r\n\r\n")
            if b" 200 " not in head.split(b"\r\n")[0]:
                return False
            return len(body) >= 512 or len(buf) >= need
        except Exception:
            return False
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass


async def run(items: list[tuple[str, str]], workers: int, timeout: float, need: int) -> dict[str, list[str]]:
    sem = asyncio.Semaphore(workers)
    passed: dict[str, list[str]] = {}
    done = 0
    t0 = time.time()

    async def one(h: str, u: str):
        nonlocal done
        ok = await check(u, timeout, need, sem)
        done += 1
        if ok:
            passed.setdefault(h, []).append(u)
        if done % 1000 == 0:
            log(f"  {done}/{len(items)}  活 {sum(len(v) for v in passed.values())}  "
                f"{done / max(time.time() - t0, .01):.0f} 条/秒")

    await asyncio.gather(*(one(h, u) for h, u in items))
    return passed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=400)
    ap.add_argument("--timeout", type=float, default=3.0)
    ap.add_argument("--need", type=int, default=2048)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    nodes = {n["h"]: n for n in idx.get("nodes") or []}
    chans = idx.get("channels") or []
    log(f"待验 {len(chans)} 条 / {len(nodes)} 台，并发 {args.workers}，超时 {args.timeout}s")

    items = [(c["h"], c["u"]) for c in chans]
    t0 = time.time()
    passed = asyncio.run(run(items, args.workers, args.timeout, args.need))
    good = sum(len(v) for v in passed.values())
    log(f"完成：{good}/{len(items)} 可播（{good / len(items):.0%}），用时 {time.time() - t0:.0f}s")

    if args.dry_run:
        return

    books = {}
    by_host = {}
    for c in chans:
        by_host.setdefault(c["h"], []).append(c)
    verified = 0
    for h, node in nodes.items():
        good_urls = set(passed.get(h, []))
        kept = [c for c in by_host.get(h, []) if c["u"] in good_urls]
        if kept:
            verified += 1
            books[h] = {"h": h, "p": node.get("pn") or "未知", "isp": node.get("isp") or "",
                        "channels": [{"n": c["n"], "u": c["u"], "g": c.get("g")} for c in kept]}

    # ---- 合并保护（2026-11-19 修复）----
    # 本轮验活失败的节点不再整台剔除：保留其原有频道写入索引。
    # 是否淘汰交给 nodes_state.json 的 fails 计数 + prune.py
    # （30 天没动静 且 fails>=3 才删），订阅文件由 build_subs 按 fails>=3 过滤。
    retained = 0
    for h, node in nodes.items():
        if h in books:
            continue
        mine = by_host.get(h) or []
        if mine:
            retained += 1
            books[h] = {"h": h, "p": node.get("pn") or "未知", "isp": node.get("isp") or "",
                        "channels": [{"n": c["n"], "u": c["u"], "g": c.get("g")} for c in mine]}

    out = build(list(books.values()))
    save(out, INDEX)
    log(f"新索引：{out['stats']['nodes']} 台 / {out['stats']['streams']} 条 / "
        f"{out['stats']['channels']} 个频道名  （本轮验活通过 {verified} 台，"
        f"保留待复验 {retained} 台）")


if __name__ == "__main__":
    main()
