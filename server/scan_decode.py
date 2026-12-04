#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可解码性检测（增量版）：流能出字节 ≠ 播放器能播。

实测多数网关返回的 TS 里没有 SPS/PPS（H.264 参数集），播放器拿不到参数就没法初始化解码器，
表现就是"有流量但黑屏"。这里按 NAL 特征筛一遍，只有带参数集的才算真能播。

_DECINC 2026-11-24 按 URL 缓存结论，只复核过期的：
  - 参数集出现的偏移中位 167KB、p90 585KB，所以读取上限不能降（降了会误杀一半能解码的流）；
  - 真正浪费的是每轮把 5000 条 live 全扫一遍，其中大半几分钟前刚扫过。
  - ok=True 结论缓存 30 天，ok=False 缓存 3 天（坏的可能恢复，给短一点的复核周期）。
  - --full 强制全量复核（例如怀疑网关整体换了转码器时手动跑一次）。
"""
import asyncio
import json
import sys
import time
from pathlib import Path

STATE = Path("/opt/mcast-api/data/url_state.json")
LIVE = Path("/opt/mcast-api/data/live_urls.json")
DEC = Path("/opt/mcast-api/data/decodable.json")
DSTATE = Path("/opt/mcast-api/data/decode_state.json")   # _DECINC {url: {"ok": bool, "ts": epoch}}

TTL_OK = 30 * 86400      # 可解码：30 天复核一次
TTL_BAD = 3 * 86400      # 不可解码：3 天后重试
KEEP_DAYS = 90           # state 里超过 90 天没更新的条目清掉


async def decodable(url, sem, timeout=6.0, need=700_000):
    """读到参数集出现或超时为止；返回 True/False。"""
    async with sem:
        try:
            rest = url.split("://", 1)[1]
            hostport, _, path = rest.partition("/")
            host, _, port = hostport.partition(":")
            rd, wr = await asyncio.wait_for(asyncio.open_connection(host, int(port or 80)), timeout)
            wr.write((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\n"
                      "User-Agent: VLC/3.0\r\nConnection: close\r\n\r\n").encode())
            await asyncio.wait_for(wr.drain(), timeout)
            buf = b""
            head = b""
            while len(buf) < need:
                c = await asyncio.wait_for(rd.read(65536), timeout)
                if not c:
                    break
                if not head:
                    head = c[:200]
                buf += c
                if (b"\x00\x00\x01\x67" in buf or b"\x00\x00\x01\x40" in buf
                        or b"\x00\x00\x01\x68" in buf):
                    wr.close()
                    return True
            wr.close()
            if not head.startswith(b"HTTP/1.") or b" 200 " not in head.split(b"\r\n")[0]:
                return False
            return False
        except Exception:
            return False


def load(p, d=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return d if d is not None else {}


async def main():
    full = "--full" in sys.argv
    urls = load(LIVE, [])
    if not urls:
        print("没有 live_urls")
        return
    now = time.time()
    ds = load(DSTATE, {})

    # 首次运行：用现有 decodable.json 当既有结论继承下来。
    # 时间戳在 9~30 天前之间随机打散，避免 5 天后 1800 条同时过期、单轮流量突刺。
    if not ds:
        import random
        for u in load(DEC, []):
            ds[u] = {"ok": True, "ts": now - random.uniform(0.3, 1.0) * TTL_OK}
        print(f"初始化缓存：继承 {len(ds)} 条既有的可解码结论")

    def expired(u):
        v = ds.get(u)
        if not v:
            return True
        ttl = TTL_OK if v.get("ok") else TTL_BAD
        return now - float(v.get("ts") or 0) > ttl

    cand = list(urls) if full else [u for u in urls if expired(u)]
    skip = len(urls) - len(cand)
    print(f"解码{'全量' if full else '增量'}：候选 {len(cand)}/{len(urls)}"
          f"（跳过 {skip} 条缓存未过期），预计省 {skip * 1.04:.0f} MB")

    if cand:
        sem = asyncio.Semaphore(60)
        t0 = time.time()
        res = await asyncio.gather(*(decodable(u, sem) for u in cand))
        for u, ok in zip(cand, res):
            ds[u] = {"ok": bool(ok), "ts": now}
        print(f"本轮扫 {len(cand)} 条、可解码 {sum(res)} 条，耗时 {time.time() - t0:.0f}s")

    # 清掉长期没再出现、也没更新的条目，避免 state 无限膨胀
    cut = now - KEEP_DAYS * 86400
    ds = {u: v for u, v in ds.items() if float(v.get("ts") or 0) >= cut}
    DSTATE.write_text(json.dumps(ds, ensure_ascii=False), encoding="utf-8")

    live_set = set(urls)
    good = sorted(u for u, v in ds.items() if v.get("ok") and u in live_set)
    DEC.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")

    # url_state 里那份 decodable 标记继续维护，证据链页读的是它
    st = load(STATE, {})
    for u in urls:
        v = st.get(u)
        if v is None:
            continue
        if u in ds:
            v["decodable"] = bool(ds[u].get("ok"))
    try:
        STATE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    print(f"可解码 {len(good)}/{len(urls)}（缓存共 {len(ds)} 条结论）")


if __name__ == "__main__":
    asyncio.run(main())
