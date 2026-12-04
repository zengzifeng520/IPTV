#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网关级快速熔断 —— 每 10 分钟对「订阅里出现的网关 + 已拉黑的网关」做一次 TCP 探活。

为什么需要它：
  验流是逐条线路跑的，一轮只覆盖 1/6，某台网关要等几十分钟才轮到。
  可网关一旦挂掉，它下面几十上百条线路会同时变黑。实测：
    106.5.100.48:6001 连败 16 次、挂了 21 小时，36 条照发（江西 9 个地面频道全黑）
    60.0.97.175:9999  挂了 21 小时，285 条照发
  用户看到的就是「验流能通过、点开播不了」。

只做最低成本的判断：TCP 连不上 = 一定播不了，直接拉黑（连续 2 次才算，避免抖动）。
端口开着不代表流是好的，所以它只负责「快速剔除」，不负责「恢复」——
恢复仍然交给验流：TCP 通了就把 fails 清零，让线路重新回到候选池接受验流。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

B = Path("/opt/mcast-api")
DATA = B / "data"
DEAD = DATA / "dead_hosts.json"        # ["h:port", ...] 当前拉黑
PROBE = DATA / "gw_probe.json"         # {h: {"fails": n, "last_ok": ts, "last_check": ts}}
SUB = B / "static/tv/data/public/sub"

CONC = int(os.environ.get("MCAST_GW_CONC", "120"))
TIMEOUT = float(os.environ.get("MCAST_GW_TIMEOUT", "3.0"))
THRESH = int(os.environ.get("MCAST_GW_THRESH", "2"))


def load(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def sub_hosts() -> set:
    """只扫最近两天目录，避免把 60 天滚动目录全读一遍。"""
    out = set()
    dirs = sorted([d for d in SUB.iterdir() if d.is_dir()], key=lambda d: d.name)[-2:]
    for d in dirs:
        for f in d.glob("*.m3u"):
            try:
                for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if line.startswith("http"):
                        out.add(line.split("://", 1)[1].split("/", 1)[0])
            except Exception:
                continue
    return out


async def tcp(hostport: str, sem):
    async with sem:
        host, _, port = hostport.partition(":")
        try:
            r, w = await asyncio.wait_for(
                asyncio.open_connection(host, int(port or 80)), timeout=TIMEOUT)
            w.close()
            return hostport, True, ""
        except Exception as e:
            return hostport, False, type(e).__name__


async def probe_all(hosts):
    sem = asyncio.Semaphore(CONC)
    return await asyncio.gather(*(tcp(h, sem) for h in hosts))


def main():
    dead = set(load(DEAD, []))
    probe = load(PROBE, {})
    hosts = sub_hosts() | dead
    if not hosts:
        print("没有可探测的网关")
        return 0

    now = time.time()
    res = asyncio.run(probe_all(sorted(hosts)))
    newly_dead, revived = [], []
    # 连接被拒是明确信号（端口真的关了），一次就拉黑；
    # 超时可能是链路抖动或对端打满，要连续两次才拉黑。
    HARD = {"ConnectionRefusedError", "ConnectionResetError", "ConnectionAbortedError"}
    for h, ok, err in res:
        v = probe.setdefault(h, {"fails": 0, "last_ok": 0, "last_check": 0})
        v["last_check"] = now
        if ok:
            v["fails"] = 0
            v["last_ok"] = now
            if h in dead:
                dead.discard(h)
                revived.append(h)
        else:
            v["fails"] = int(v.get("fails") or 0) + 1
            need = 1 if err in HARD else THRESH
            if v["fails"] >= need and h not in dead:
                dead.add(h)
                newly_dead.append(h)
                v["err"] = err

    DEAD.write_text(json.dumps(sorted(dead), ensure_ascii=False), encoding="utf-8")
    PROBE.write_text(json.dumps(probe, ensure_ascii=False), encoding="utf-8")

    # 复活的网关把 nodes_state 的连败计数清零，否则 gen_public 的 fails>=3 熔断不可逆，
    # 一台被误杀的网关永远回不来（TCP 通了但还在黑名单里）。
    if revived:
        try:
            p = DATA / "nodes_state.json"
            st = json.loads(p.read_text(encoding="utf-8"))
            for h in revived:
                if h in st:
                    st[h]["fails"] = 0
            p.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            print(f"nodes_state 回写跳过：{type(e).__name__}")

    print(f"{time.strftime('%F %T')} 探测 {len(res)} 台：新拉黑 {len(newly_dead)}，"
          f"复活 {len(revived)}，累计黑名单 {len(dead)}")
    for h in newly_dead:
        print(f"  - {h}  fails={probe[h]['fails']}")
    for h in revived:
        print(f"  + {h}")

    # 有变化才重发订阅，没变化不折腾静态文件
    if newly_dead or revived:
        r = subprocess.run([sys.executable, "gen_public.py"], cwd=str(B),
                           capture_output=True, text=True, timeout=300)
        tail = (r.stdout or "").strip().splitlines()[-1:] or [""]
        print(f"  重发订阅：{tail[0]}")
        if r.returncode != 0:
            print(f"  gen_public 失败：{(r.stderr or '')[-300:]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
