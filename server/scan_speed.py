#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测每台网关的实际码率，写 speed.json，供列表显示"这条线多快"。

方法：取该网关的前几条频道，真拉 3 秒（最多 12 MB），用「总字节 / 用时」算 Mbps。
比 ping 有意义——码率直接决定画质，也能间接看出线路是否吃紧。

输出：{"ip:port": {"mbps": 12.4, "ms": 210}}
用法：python3 scan_speed.py [--workers 12] [--secs 3]
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

INDEX = Path(os.environ.get("MCAST_INDEX", "/opt/mcast-api/data/mcast_index.json"))
OUT = Path(os.environ.get("MCAST_SPEED", "/opt/mcast-api/data/speed.json"))
UA = "VLC/3.0"


def measure(url: str, secs: float = 3.0, cap: int = 8 * 1024 * 1024) -> dict | None:
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            first = None
            got = 0
            while got < cap and time.time() - t0 < secs:
                b = r.read(65536)
                if not b:
                    break
                if first is None:
                    first = time.time() - t0
                got += len(b)
    except Exception:
        return None
    dt = time.time() - t0
    if got < 512 * 1024 or dt <= 0:
        return None
    return {"mbps": round(got * 8 / dt / 1e6, 1), "ms": int((first or dt) * 1000)}


def measure_hls(url: str) -> dict | None:
    """HLS 用「一个分片的体积 / 时长」算码率，不用等整段流。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            txt = r.read(200_000).decode("utf-8", "ignore")
    except Exception:
        return None
    if "#EXTM3U" not in txt:
        return None
    base = url.rsplit("/", 1)[0] + "/"
    dur, seg = None, None
    for line in txt.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            try:
                dur = float(line[8:].split(",")[0])
            except Exception:
                dur = None
        elif line and not line.startswith("#") and line.lower().split("?")[0].endswith((".ts", ".m4s", ".mp4", ".m4v")):
            seg = line
            if dur:
                break
    if not seg or not dur:
        return None
    seg_url = seg if seg.startswith("http") else base + seg.lstrip("./")
    try:
        req = urllib.request.Request(seg_url, headers={"User-Agent": UA})
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=10) as r:
            data = r.read(6 * 1024 * 1024)
        dt = time.time() - t0
        if len(data) < 20_000:
            return None
        return {"mbps": round(len(data) * 8 / dur / 1e6, 1), "ms": int(dt * 1000)}
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--secs", type=float, default=3.0)
    args = ap.parse_args()

    by_host: dict[str, list[str]] = {}
    best_path = Path("/opt/mcast-api/data/best.json")
    if best_path.exists():
        try:
            best = json.loads(best_path.read_text(encoding="utf-8"))
            for h, u in best.items():
                by_host.setdefault(h, []).append(u)
        except Exception:
            pass
    for path in [INDEX, Path("/opt/mcast-api/data/mcast_extra.json")]:
        if not path.exists():
            continue
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for c in d.get("channels") or []:
            if c.get("u") and c["u"] not in by_host.get(c["h"], []):
                by_host.setdefault(c["h"], []).append(c["u"])

    hosts = list(by_host)
    print(f"测速 {len(hosts)} 台网关（每台 {args.secs:.0f} 秒）…", flush=True)

    def work(h):
        for u in by_host[h][:4]:           # 前四条里有一条通就够
            d = measure(u, args.secs)
            if d:
                return h, d
            if ".m3u8" in u:               # HLS 走分片码率
                d = measure_hls(u)
                if d:
                    return h, d
        return h, None

    out, ok = {}, 0
    with ThreadPoolExecutor(args.workers) as ex:
        for i, (h, d) in enumerate(ex.map(work, hosts), 1):
            if d:
                out[h] = d
                ok += 1
                print(f"  [{i}/{len(hosts)}] {h} {d['mbps']} Mbps / {d['ms']}ms", flush=True)
            else:
                print(f"  [{i}/{len(hosts)}] {h} 测速失败", flush=True)

    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, OUT)
    if out:
        vals = sorted(v["mbps"] for v in out.values())
        print(f"完成 {ok}/{len(hosts)}，中位 {vals[len(vals) // 2]} Mbps，"
              f"最高 {vals[-1]}，最低 {vals[0]} -> {OUT}", flush=True)
    else:
        print("没有测到数据", flush=True)


if __name__ == "__main__":
    main()
