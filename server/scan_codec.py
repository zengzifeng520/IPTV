#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扫描每个网关的视频编码，写 codec.json，供页面判断"能不能在浏览器里播"。

背景：4K 频道基本都是 H.265(HEVC)，Chrome 的 MSE 解不了，点播放必然报错。
提前把编码标出来，比让用户逐个试要体面。

输出：/opt/mcast-api/data/codec.json   {"ip:port": {"vc":"hevc","w":3840,"h":2160}}
用法：python3 scan_codec.py [--workers 6] [--timeout 12]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

INDEX = Path(os.environ.get("MCAST_INDEX", "/opt/mcast-api/data/mcast_index.json"))
OUT = Path(os.environ.get("MCAST_CODEC", "/opt/mcast-api/data/codec.json"))


def probe(url: str, timeout: int = 12) -> dict | None:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height", "-of", "csv=p=0", url],
            capture_output=True, text=True, timeout=timeout)
        line = (r.stdout or "").strip().splitlines()
        if not line:
            return None
        parts = line[0].split(",")
        vc = parts[0].strip() or "?"
        w = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        h = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        return {"vc": vc, "w": w, "h": h}
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--timeout", type=int, default=12)
    args = ap.parse_args()

    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    by_host: dict[str, list[str]] = {}
    for c in idx.get("channels") or []:
        by_host.setdefault(c["h"], []).append(c["u"])

    hosts = list(by_host)
    print(f"扫描 {len(hosts)} 台网关的编码…", flush=True)
    old = {}
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            old = {}

    def work(h):
        urls = by_host[h][:2]
        for u in urls:
            d = probe(u, args.timeout)
            if d:
                return h, d
        return h, None

    out = dict(old)
    ok = 0
    with ThreadPoolExecutor(args.workers) as ex:
        for i, (h, d) in enumerate(ex.map(work, hosts), 1):
            if d:
                out[h] = d
                ok += 1
                print(f"  [{i}/{len(hosts)}] {h} {d['vc']} {d['w']}x{d['h']}", flush=True)
            else:
                print(f"  [{i}/{len(hosts)}] {h} 探测失败", flush=True)

    # 只保留当前索引里还存在的网关
    out = {h: v for h, v in out.items() if h in by_host}
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, OUT)
    stats: dict[str, int] = {}
    for v in out.values():
        stats[v["vc"]] = stats.get(v["vc"], 0) + 1
    print(f"完成 {ok}/{len(hosts)}，分布 {stats} -> {OUT}", flush=True)


if __name__ == "__main__":
    main()
