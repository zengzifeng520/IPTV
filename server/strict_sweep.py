#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""strict_sweep.py —— 订阅线路的持续可用性清扫（2026-11-26）

为什么单独做而不塞进 build_subs：
    build_subs 一轮要覆盖 1.4 万条，只能开到 120 并发；这个并发下慢网关
    建连都困难，2~3 秒读不到几 KB 就被判死——实测抽 20 条「被判死」的源，
    16 条单独复核能读到 1~18MB，全是误杀。
    所以判死这件事必须低并发单独做：16 并发、每条 3.5 秒，误杀率接近 0
    （实测 60 条样本通过 57，剩下 3 条 2 条真死 1 条 HLS 索引）。

判据：
    3.5 秒内累计 ≥48KB 字节，或响应体以 #EXTM3U 开头且含 #EXTINF（HLS 索引）。
    「给 4KB 就断」「HTTP 200 但 body 空」这类骗过轻量探活的源过不了。

判死节奏：
    连续 3 次清扫失败才拉黑，避免偶发抖动。拉黑写进 dead_urls.json（6 小时过期），
    build_subs / gen_public 都会读，避免下一轮轻量验流又把它判活、来回横跳。
"""
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

B = Path("/opt/mcast-api")
DATA = B / "data"
LIVE = DATA / "live_urls.json"
SWEEP = DATA / "strict_sweep.json"      # {url: {"ok": ts, "fail": n}}
DEAD = DATA / "dead_urls.json"          # {url: ts}  拉黑，带 TTL
SUBROOT = B / "static/tv/data/public/sub"

CONC = int(os.environ.get("MCAST_SWEEP_CONC", "40"))
HOST_CONC = int(os.environ.get("MCAST_SWEEP_HOST_CONC", "3"))   # 同一台网关最多同时几条
SECS = float(os.environ.get("MCAST_SWEEP_SECS", "4.0"))
NEED = int(os.environ.get("MCAST_SWEEP_NEED", str(48 * 1024)))
FAIL2DEAD = int(os.environ.get("MCAST_SWEEP_FAIL", "3"))
DEAD_TTL = float(os.environ.get("MCAST_SWEEP_TTL", "21600"))   # 6 小时
LIMIT = int(os.environ.get("MCAST_SWEEP_LIMIT", "0"))          # 0=不限制


def load(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def save(p, obj):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def sub_urls():
    """取最新一天订阅目录里的线路。

    默认只取**每个频道的第一条**：播放器点开就是先播这条，它死了用户直接看到黑屏；
    备线要手动切换才会碰到，优先级低。全部线路 3600 条要扫 15 分钟，
    只扫首条 1050 条约 4 分钟，正好一小时一轮。MCAST_SWEEP_FIRST=0 可改成全扫。
    """
    try:
        dirs = sorted([d for d in SUBROOT.iterdir() if d.is_dir()], key=lambda d: d.name)
    except Exception:
        return []
    if not dirs:
        return []
    first_only = os.environ.get("MCAST_SWEEP_FIRST", "1") not in ("0", "no", "")
    out, got = [], False
    f = dirs[-1] / "all.m3u"
    if not f.is_file():
        return []
    for L in f.read_text(encoding="utf-8", errors="ignore").splitlines():
        L = L.strip()
        if L.startswith("#EXTINF"):
            got = False
        elif L.startswith("http"):
            if (not first_only) or (not got):
                out.append(L)
            got = True
    return out


_HSEM = {}


def host_sem(hp):
    """同一台网关限并发。一台 udpxy 往往挂几十个频道，
    全局 16 并发时可能几十个连接同时打到它身上，直接把它压到不出流——
    实测就把 5 条能读 1.6~3.9MB 的好源误判成死链。"""
    s = _HSEM.get(hp)
    if s is None:
        s = asyncio.Semaphore(HOST_CONC)
        _HSEM[hp] = s
    return s


async def probe(u, sem):
    hp = u.split("://", 1)[1].partition("/")[0]
    async with sem:
        async with host_sem(hp):
            r = await _probe_inner(u, hp)
            if r[3]:
                return r
            # 这一轮内立刻重试一次：慢网关偶发建连失败/首包超时很常见，
            # 一次失败就记 fail 会把能播的源误杀（实测 11 条拉黑里 3 条其实是 2~7MB 的好源）。
            await asyncio.sleep(1.5)
            return await _probe_inner(u, hp)


async def _probe_inner(u, hp):
    _, _, path = u.split("://", 1)[1].partition("/")
    host, _, port = hp.partition(":")
    t0 = time.monotonic()
    total = 0
    head = b""
    try:
        r, w = await asyncio.wait_for(
            asyncio.open_connection(host, int(port or 80)), timeout=4.0)
        w.write(("GET /%s HTTP/1.1\r\nHost: %s\r\nUser-Agent: VLC/3.0\r\n"
                 "Connection: close\r\n\r\n" % (path, hp)).encode())
        await asyncio.wait_for(w.drain(), timeout=1.0)
        hdr = b""
        while time.monotonic() - t0 < SECS:
            left = SECS - (time.monotonic() - t0)
            try:
                c = await asyncio.wait_for(r.read(65536), timeout=min(max(left, 0.05), 0.8))
            except asyncio.TimeoutError:
                continue
            if not c:
                break
            if b"\r\n\r\n" not in hdr:
                hdr += c
                body = hdr.split(b"\r\n\r\n", 1)[-1]
            else:
                body = c
            total += len(body)
            if len(head) < 400:
                head += body[:400]
        try:
            w.close()
        except Exception:
            pass
    except Exception:
        return u, total, head, False
    if not (hdr.startswith(b"HTTP/1.") and b" 200 " in hdr.split(b"\r\n")[0]):
        return u, total, head, False
    if b"#EXTM3U" in head[:300]:
        return u, total, head, b"#EXTINF" in head
    return u, total, head, total >= NEED


async def main():
    if os.environ.get("MCAST_SWEEP_OFF", "") in ("1", "yes"):
        print("清扫已关闭")
        return
    urls = sub_urls()
    if not urls:
        print("订阅目录里没有线路，跳过")
        return
    urls = list(dict.fromkeys(urls))
    st = load(SWEEP, {})
    dead = load(DEAD, {})
    now = time.time()

    # 过期拉黑自动解除
    before = len(dead)
    dead = {u: t for u, t in dead.items() if now - float(t or 0) < DEAD_TTL}
    if before != len(dead):
        print("解除过期拉黑 %d 条" % (before - len(dead)))

    # 优先扫最久没扫过的
    urls.sort(key=lambda u: float((st.get(u) or {}).get("ok") or 0))
    if LIMIT > 0:
        urls = urls[:LIMIT]

    t0 = time.time()
    sem = asyncio.Semaphore(CONC)
    res = await asyncio.gather(*(probe(u, sem) for u in urls))
    dur = time.time() - t0

    okn = badn = newdead = 0
    for u, total, head, ok in res:
        rec = st.setdefault(u, {})
        if ok:
            rec["ok"] = now
            rec["fail"] = 0
            okn += 1
            dead.pop(u, None)
        else:
            rec["fail"] = int(rec.get("fail") or 0) + 1
            rec["last_fail"] = now
            rec["bytes"] = total
            badn += 1
            if rec["fail"] >= FAIL2DEAD:
                if u not in dead:
                    newdead += 1
                dead[u] = now

    save(SWEEP, st)
    save(DEAD, dead)
    print("清扫 %d 条（并发 %d，%.0f 秒）：通过 %d，失败 %d，新增拉黑 %d，累计拉黑 %d"
          % (len(res), CONC, dur, okn, badn, newdead, len(dead)))


if __name__ == "__main__":
    asyncio.run(main())
