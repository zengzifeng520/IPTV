#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定时生成静态订阅文件 —— 播放器要的是"点开就有"，不能让它等 14 秒验流。

思路：
  live=1 是请求时现验，快是快但 6~14 秒，很多播放器 5 秒就超时；
  这里改成后台每 10 分钟验一次，把结果写成静态 m3u，
  播放器拉的是文件，毫秒级返回，内容最多旧 10 分钟。

输出：/opt/mcast-api/static/sub/{key}.m3u
  all.m3u            全国组播
  gd.m3u / cq.m3u …  按省份代码
用法：python3 build_subs.py [--workers 300]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

INDEX = Path(os.environ.get("MCAST_INDEX", "/opt/mcast-api/data/mcast_index.json"))
OUT = Path(os.environ.get("MCAST_SUBS", "/opt/mcast-api/static/sub"))
NODE_ID = Path(os.environ.get("MCAST_NODE_IDS", "/opt/mcast-api/data/node_ids.json"))
LIVE_PATH = Path(os.environ.get("MCAST_LIVE", "/opt/mcast-api/data/live_urls.json"))
SUB_HOST = "https://39-108-79-79.sslip.io"
try:
    import epglogo as _el   # 台标 + EPG（2026-11-27）
except Exception:
    _el = None
LINES_PER_CH = int(os.environ.get("MCAST_LINES", "10"))
# 2026-11-25：全库 4.2 万条源，全量验一轮 ~4 分钟，不能每小时都跑。
# 改成按 URL 哈希分片，每小时只验 1/SHARDS 的未覆盖源，SHARDS 小时全库覆盖一遍。
# 发车窗口(gen_public)是 24h，所以 SHARDS 只要 <24 就不会掉频道。
SHARDS = int(os.environ.get("MCAST_SHARDS", "6"))
P0_WIN = int(os.environ.get("MCAST_P0_WIN", str(12 * 3600)))   # 可播源复验窗口



READ_BYTES = int(os.environ.get("MCAST_READ_BYTES", "4096"))
CONN_TIMEOUT = float(os.environ.get("MCAST_CONN_TIMEOUT", "1.5"))
READ_BUDGET = float(os.environ.get("MCAST_READ_BUDGET", "4.0"))


class _Bucket:
    """2026-11-29：验流全局令牌桶。

    120 并发同时拉流，瞬时需求接近 1Gbps，而出口峰值只有 200Mbps。结果一验流就把
    出口打满：用户看直播卡住，验流自己也读不满预算，大批好源被判死（实测 19432 条
    只过 956 条），订阅随之缩水。这里给所有验流连接一个共享速率上限，
    只占出口的一小部分，宁可慢一点也不能影响在看的人。
    """
    __slots__ = ("rate", "cap", "tokens", "ts", "lock")

    def __init__(self, mbps: float):
        self.rate = max(1.0, float(mbps)) * 125000.0   # Mbps -> bytes/s
        self.cap = self.rate * 1.0                     # 最多攒 1 秒的量，防突发
        self.tokens = self.cap * 0.4
        self.ts = time.monotonic()
        self.lock = asyncio.Lock()

    async def take(self, n: int):
        if n <= 0:
            return
        while True:
            async with self.lock:
                now = time.monotonic()
                self.tokens = min(self.cap, self.tokens + (now - self.ts) * self.rate)
                self.ts = now
                if self.tokens >= n:
                    self.tokens -= n
                    return
                wait = (n - self.tokens) / self.rate
            await asyncio.sleep(min(max(wait, 0.002), 0.5))


# 默认只给验流 64Mbps（出口峰值实测 200Mbps 左右，留足余量给中转和运维）
_VB = _Bucket(float(os.environ.get("MCAST_VERIFY_MBPS", "64")))


async def alive(url: str, timeout: float, sem, strict: bool = False) -> bool:
    """单条探活。2026-11-25 提速：原实现每读一次都给 timeout、每次只读 8KB 里的一小块，
    慢源光读数据就能耗 4~5 秒（实测成功 p50=2.94s、p90=4.84s）。
    改成 connect 单独短超时 + 读数据走总预算 + 一次 read(65536)，单条耗时减半。

    2026-11-26：加 strict 模式，在同一连接里多读一会儿。
    快筛只读 4KB——8Mbps 的流 4 毫秒就凑够了，于是「首包有数据、随即断流」
    「HTTP 200 但 body 是空的」「网关认不出参数返回空白页」都能骗过它。
    strict 要求 TS_SECS 秒内累计 TS_NEED 字节。**注意必须复用同一个连接**：
    第一次试过改成「快筛通过后再单独连一次复验」，结果 udpxy 的前一个会话还没释放，
    578 条里误杀 468 条（实测复核 24/24 都是好源），等于把好源全砍了。
    """
    async with sem:
        t0 = time.monotonic()
        w = None
        need = TS_NEED if strict else READ_BYTES
        budget = TS_SECS if strict else READ_BUDGET
        try:
            rest = url.split("://", 1)[1]
            hostport, _, path = rest.partition("/")
            host, _, port = hostport.partition(":")
            reader, w = await asyncio.wait_for(
                asyncio.open_connection(host, int(port or 80)),
                timeout=min(CONN_TIMEOUT, timeout))
            w.write((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\n"
                     "User-Agent: VLC/3.0\r\nConnection: close\r\n\r\n").encode())
            await asyncio.wait_for(w.drain(), timeout=1.0)
            buf = b""
            while len(buf) < need + 2048:
                left = budget - (time.monotonic() - t0)
                if left <= 0.02:
                    break
                chunk = await asyncio.wait_for(reader.read(65536), timeout=left)
                if not chunk:
                    break
                await _VB.take(len(chunk))      # 全体验流共享 64Mbps 上限
                buf += chunk
            if not (buf.startswith(b"HTTP/1.") and b" 200 " in buf.split(b"\r\n")[0]):
                return False
            body = buf.split(b"\r\n\r\n", 1)[-1]
            # HLS 索引(m3u8)本身只有 400~500 字节，套 4096 字节门槛会把正常源全判死
            # （实测 452 条 m3u8 只有 0.9% 通过，实际抽 30 条 23 条返回有效索引）
            if b"#EXTM3U" in body[:300]:
                ok = b"#EXTINF" in body
            elif strict:
                # 读满这么长时间还没断，本身就是可播的证据；再要求一下确实是流而不是错误页
                ok = len(body) >= need
            else:
                ok = len(buf) >= READ_BYTES
            if ok:
                _LAT[(url or "").strip()] = round(time.monotonic() - t0, 3)
            return ok
        except Exception:
            return False
        finally:
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass


async def verify(rows, workers=300, cap=None):
    """两级验流：先每台抽 2 条踢掉死网关，再对活网关的地址逐条验。

    只验网关会让订阅里混进大量死链——用户看到的就是"一个频道都播不了"。
    """
    by_host: dict[str, list] = {}
    for r in rows:
        by_host.setdefault(r["h"], []).append(r)
    sem = asyncio.Semaphore(workers)

    # 2026-11-26：同一台网关的线路要限并发。
    # udpxy 的 max_clients 通常只有 5~10，800 并发打过去时同一台的连接会互相挤掉，
    # 表现就是「几条明明能播的线同时被判死」。实测江西 106.5.101.92 上 8 条，
    # 并发验只过 4 条，单独 curl 8 条全部 3MB+。
    # 2026-11-29：4 -> 2。udpxy 的 max_clients 一般 5~10，4 条同时拉已经会互相挤掉；
    # 降并发也能压低瞬时连接数，减少被云侧安全策略当成扫描的概率。
    _HS = int(os.environ.get("MCAST_HOST_CONC", "2"))
    _hsem: dict[str, asyncio.Semaphore] = {}

    def hs(h: str) -> asyncio.Semaphore:
        s = _hsem.get(h)
        if s is None:
            s = _hsem[h] = asyncio.Semaphore(_HS)
        return s

    def prio(r):
        n = (r.get("n") or "").upper()
        return 2 if ("4K" in n or "8K" in n or "HEVC" in n) else 0

    # 2026-11-26：预筛改成「只拦从没活过的死网关」。
    # 原来每台无条件抽 2 条，udpxy 在 800 并发下这两条一起超时，一台好网关就被整台扔掉，
    # 它下面几十上百条能播的线路跟着消失——实测一轮能误杀 1900 多条（间隔复核 24/24 都是好源）。
    # 现在只要这台网关 12 小时内活过，就完全不预筛，交给下面的逐条验流判定。
    try:
        _nst = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        _nst = {}
    _NOW = time.time()

    def _gw_warm(h):
        v = _nst.get(h) or {}
        lo = v.get("last_ok") or 0
        try:
            return bool(lo) and (_NOW - float(lo)) < 12 * 3600
        except (TypeError, ValueError):
            return False

    async def gate(h):
        if _gw_warm(h):
            return h, True
        cand = sorted(by_host[h], key=prio)[:2]
        async with hs(h):
            res = await asyncio.gather(*(alive(r["u"], 2.0, sem) for r in cand))
        return h, any(res)

    pairs = await asyncio.gather(*(gate(h) for h in by_host))
    keep_hosts = {h for h, ok in pairs if ok}
    keep = [r for r in rows if r["h"] in keep_hosts]
    if cap:
        keep = keep[:cap]
    # 2026-11-26：首次判活（streak==0）的源，在同一次连接里多读 2 秒/150KB。
    # 为什么不能「先快筛、再单独连一次复验」：udpxy 上一个会话还没释放，第二次连接
    # 拿不到数据，实测 578 条里误杀 468 条（间隔复核 24/24 都是好源）。
    _ust = {}
    _sdead = set()
    if STRICT:
        try:
            _ust = load_urlstate()
        except Exception:
            _ust = {}
        # strict_sweep 拉黑的源（连续 2 次低并发清扫读不到数据）。6 小时自动过期，
        # 过期后会重新验流，不会永久丢掉。这里直接跳过，省一次必然失败的连接。
        try:
            _sdead = set(json.loads(
                Path("/opt/mcast-api/data/dead_urls.json").read_text(encoding="utf-8")))
        except Exception:
            _sdead = set()

    async def one(r):
        u = (r.get("u") or "").strip()
        if u in _sdead:
            return False
        st = int((_ust.get(u) or {}).get("streak") or 0)
        # 2026-11-26 抽检式持续复验：原来只在「首次判活」时做严格复验，
        # 结果「开头给 4KB 然后立刻断」的源每轮都算通过、streak 一路涨到几十，
        # 用户点开黑屏而验流记录一切正常（实测天津新闻广播 streak=4 仍然 0 字节）。
        # 改成 streak 每满 STRICT_EVERY 轮强制压测一次：2 秒内必须出满 TS_NEED 字节。
        # 代价是每轮多几百条 × 2 秒，分摊在 120 并发里约多 10 秒。
        strict = (st == 0) or (STRICT_EVERY > 0 and st % STRICT_EVERY == 0)
        async with hs(r["h"]):
            return await alive(u, 2.0, sem, strict=strict)

    res = await asyncio.gather(*(one(r) for r in keep))
    good = [r for r, ok in zip(keep, res) if ok]
    return good, len(by_host), len(keep_hosts)


# 持续复验门槛：TS_SECS 秒内至少 TS_NEED 字节（150KB/2s ≈ 0.6Mbps）。
# 组播标清最低也有 2Mbps，HLS 索引单独走 #EXTM3U 分支不比吞吐，所以不会误杀。
STRICT = os.environ.get("MCAST_STRICT", "1") not in ("0", "", "no")
# 每隔多少轮对已判活的源做一次严格压测（0=只做首次）。4 轮≈4 小时，比全库轮转 6 小时略快，
# 保证「开头给 4KB 就断」这类假活源最多 4 小时就会被踢掉，不会再长期挂在订阅里。
STRICT_EVERY = int(os.environ.get("MCAST_STRICT_EVERY", "4"))
TS_SECS = float(os.environ.get("MCAST_TS_SECS", "3.0"))
# 2026-11-26 门槛从 150KB/2s(0.6Mbps) 降到 48KB/3s(0.13Mbps)。
# 原来那套是「码率检验」，在 120 并发打满的时候，一台慢网关 2 秒出不了 150KB，
# 好源就被判死——实测抽 14 条被判死的源，11 条单独复核都能读到 2~4MB/4s。
# 这里改成「持续出流检验」：只要 3 秒里断断续续能出 48KB（约 4 个 TS 包组），
# 就算真能播；真正「给 4KB 就断」「HTTP 200 空 body」的源照样过不了。
TS_NEED = int(os.environ.get("MCAST_TS_NEED", str(48 * 1024)))


LAT = Path(os.environ.get("MCAST_LAT", "/opt/mcast-api/data/url_lat.json"))
_LAT: dict[str, float] = {}          # 本轮验流实测耗时（秒），拉满 READ_BYTES 所用时间
_LAT_CACHE = None


def load_lat() -> dict:
    global _LAT_CACHE
    if _LAT_CACHE is None:
        try:
            _LAT_CACHE = json.loads(LAT.read_text(encoding="utf-8"))
        except Exception:
            _LAT_CACHE = {}
    return _LAT_CACHE


def _sp_key(sp: dict, lat: dict):
    """频道内线路排序键（越小越前）。

    2026-11-25 修 bug：原写法 -float(sp.get(u, -1))，缺失时得 1，
    比任何真实速度的负值都大，导致「没测过速的线路全部排到最前面」。
    现在的优先级：实测带宽(降序) → 验流耗时(升序) → 都没数据垫底。
    """
    def k(u: str):
        v = sp.get(u)
        if v is not None:
            try:
                return (0, -float(v), 0.0)
            except (TypeError, ValueError):
                pass
        t = lat.get(u)
        if t is not None:
            try:
                return (1, 0.0, float(t))
            except (TypeError, ValueError):
                pass
        return (2, 0.0, 9e9)
    return k


def _shard_of(u: str) -> int:
    """URL -> 片号。用 md5 而不是 hash()，保证多进程/重启后分片稳定。"""
    import hashlib
    if SHARDS <= 1:
        return 0
    return int(hashlib.md5((u or "").encode("utf-8")).hexdigest()[:8], 16) % SHARDS


def load_urlstate() -> dict:
    try:
        return json.loads(URLSTATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def update_urlstate(good, all_rows):
    """记录每条地址的连续成功次数和最后成功时间，用于筛"稳定线路"。"""
    import time as _t
    st = load_urlstate()
    now = _t.time()
    ok = {(r.get("u") or "").strip() for r in good}
    for r in all_rows:
        u = (r.get("u") or "").strip()
        if not u:
            continue
        v = st.get(u) or {"streak": 0, "last_ok": 0, "fails": 0}
        if u in ok:
            v["streak"] = v.get("streak", 0) + 1
            v["last_ok"] = now
            v["fails"] = 0
        else:
            v["streak"] = 0
            v["fails"] = v.get("fails", 0) + 1
        st[u] = v
    # 只保留最近一天有动静的，避免文件无限膨胀
    st = {u: v for u, v in st.items() if now - v.get("last_ok", 0) < 86400 or v.get("fails", 0) < 5}
    URLSTATE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    return st


def pick_stable(rows, good, st):
    """从验通的地址里挑"稳定的"：连续成功 ≥2 次、40 分钟内验过、非 4K。"""
    import time as _t
    now = _t.time()
    picked = []
    for r in good:
        name = (r.get("n") or "")
        if SKIP_UHD and ("4K" in name.upper() or "8K" in name.upper()):
            continue
        v = st.get((r.get("u") or "").strip()) or {}
        if v.get("streak", 0) < STABLE_STREAK:
            continue
        if now - v.get("last_ok", 0) > FRESH_MIN * 60:
            continue
        picked.append(r)
    return picked


def write_live(good):
    """记下这一轮真正验通的地址，10 分钟那次免验流重建直接复用它。"""
    try:
        LIVE.write_text(json.dumps(sorted({r["u"] for r in good}), ensure_ascii=False),
                        encoding="utf-8")
    except Exception:
        pass


def live_set() -> set:
    if not LIVE.exists():
        return set()
    try:
        return set(json.loads(LIVE.read_text(encoding="utf-8")))
    except Exception:
        return set()


STATE = Path("/opt/mcast-api/data/nodes_state.json")
LIVE = Path("/opt/mcast-api/data/live_urls.json")
DECODABLE = Path("/opt/mcast-api/data/decodable.json")
PLAYABLE = Path("/opt/mcast-api/data/playable.json")
SPEED = Path("/opt/mcast-api/data/url_speed.json")
URLSTATE = Path("/opt/mcast-api/data/url_state.json")
STABLE_STREAK = 1          # 本轮验通即发；额外用历史可解码线路补到每频道 3 条
FRESH_MIN = 40             # 距上次成功超过 40 分钟的直接不发
SKIP_UHD = False           # 2026-11-24：4K/8K 正常发（归入「4K-节目」分组，站长按分组开关控制）


def update_state(rows: list[dict], good: list[dict]):
    """每次验流都回写状态：活的刷新 last_ok，死的 fails+1。

    这样就不会出现「未验证」——只要跑过一次订阅重建，每台都有明确结论。
    """
    import json as _json
    from datetime import date, datetime

    st = {}
    if STATE.exists():
        try:
            st = _json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            st = {}
    alive = {r["h"] for r in good}
    hosts = {r["h"] for r in rows}
    now = datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    for h in hosts:
        # 首次出现就记下时间——否则新网关永远拿不到「新上线」标记
        v = st.setdefault(h, {"first_seen": stamp, "last_ok": None, "fails": 0, "days": 1})
        if not v.get("first_seen"):
            v["first_seen"] = stamp
        if h in alive:
            v.setdefault("first_seen", None)
            v["last_ok"] = now.isoformat(timespec="seconds")
            v["fails"] = 0
            try:
                v["days"] = (date.today() - date.fromisoformat(str(v["first_seen"])[:10])).days + 1
            except Exception:
                v["days"] = 1
        else:
            v["fails"] = v.get("fails", 0) + 1
    STATE.write_text(_json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def compose_lines(fast, slow, max_per=3, extra=None, floor=3):
    """每个频道保留多条线路：先放实测快的，再补备用的，最多 max_per 条。

    用户要的是"一个频道有多条可切"，但第一条必须快——否则播放器一上来就卡，
    后面有备用也轮不到。
    """
    from collections import defaultdict, OrderedDict
    g: dict[str, list] = OrderedDict()
    seen = set()
    for r in fast:
        k = (r.get("n") or "").strip()
        if k in seen and len(g.get(k, [])) >= max_per:
            continue
        g.setdefault(k, []).append(r)
        seen.add(k)
    for r in slow:
        k = (r.get("n") or "").strip()
        arr = g.setdefault(k, [])
        if len(arr) >= max_per:
            continue
        u = (r.get("u") or "").strip()
        if any((x.get("u") or "").strip() == u for x in arr):
            continue
        arr.append(r)
    # 补到每个频道至少 floor 条：用历史验过、当前这轮没通但也没判死的路线
    if extra and floor > 1:
        # 当前这轮没验通、但历史上解码成功过的频道，也能凑成一组
        from collections import Counter as _C
        avail = _C((r.get("n") or "").strip() for r in extra)
        for k, cnt in avail.items():
            if k not in g and cnt >= floor:
                g[k] = []
        for r in extra:
            k = (r.get("n") or "").strip()
            arr = g.get(k)
            if arr is None or len(arr) >= floor:
                continue
            u = (r.get("u") or "").strip()
            if any((x.get("u") or "").strip() == u for x in arr):
                continue
            arr.append(r)

    # 按实测速率排序：快的排前面，没有测速记录的排最后
    try:
        sp = json.loads(SPEED.read_text(encoding="utf-8"))
    except Exception:
        sp = {}
    if sp or _LAT or load_lat():
        _lat2 = dict(load_lat())
        _lat2.update(_LAT)
        _k = _sp_key(sp, _lat2)
        for arr in g.values():
            arr.sort(key=lambda r: _k((r.get("u") or "").strip()))

    out = []
    thin = 0
    for k, arr in g.items():
        if len(arr) < floor:
            thin += 1          # 凑不满 floor 条：能播就发，只是线路少
        out += arr[:max(max_per, floor)]
    if thin:
        print(f"其中 {thin} 个频道不足 {floor} 条线路（能播即发，保留）", flush=True)
    return out


_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _b36(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n, 36)
        s = _B36[r] + s
    return s or "0"


def _node_ids(nodes=None) -> dict:
    """读网关短编号表；缺的号在这里补上（与 mcast_server 共用同一文件 + 文件锁）。"""
    import fcntl
    try:
        f = open(NODE_ID, "r+", encoding="utf-8")
    except FileNotFoundError:
        f = open(NODE_ID, "w+", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX)
        txt = f.read()
        try:
            m = json.loads(txt) if txt.strip() else {}
        except Exception:
            m = {}
        used = set(m.values())
        n = 1
        changed = False
        for it in nodes or []:
            h = it.get("h")
            if not h or h in m:
                continue
            while _b36(n) in used:
                n += 1
            m[h] = _b36(n)
            used.add(m[h])
            n += 1
            changed = True
        if changed:
            f.seek(0)
            f.truncate()
            f.write(json.dumps(m, ensure_ascii=False, indent=0, sort_keys=True))
            f.flush()
        return m
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        except Exception:
            pass
        f.close()


def _u_key(u: str):
    """组播地址 → "rtp/239.x.x.x:端口"；非组播返回 None。

    proxy.m3u / 短地址都靠它判断"是不是同一路组播"，2026-11-22 补上定义。
    """
    import re as _re
    m = _re.search(r"/(rtp|udp)/(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})", u or "")
    return "%s/%s:%s" % (m.group(1), m.group(2), m.group(3)) if m else None


def _short(ids: dict, h: str, u: str, k: int = 0) -> str:
    """网关地址 → /mcast/<rtp|udp>/<组播IP:端口>[/k]；压不了就退回长地址。"""
    import urllib.parse as _up
    key = _u_key(u)
    if key:
        return "%s/mcast/%s%s" % (SUB_HOST, key, ("/%d" % k) if k else "")
    return SUB_HOST + "/mcast/play?u=" + _up.quote(u or "", safe="")


def pick_lines(rows, cap, prefer=None):
    """每频道最多 cap 条，优先覆盖不同网关。prefer=刚验通的地址，排前面但不筛掉其它。"""
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r.get("n") or "", []).append(r)
    out = []
    for arr in by.values():
        if prefer:
            arr = sorted(arr, key=lambda c: 0 if (c.get("u") or "").strip() in prefer else 1)
        seen, uniq, used_h, rest = set(), [], set(), []
        for r in arr:
            u = (r.get("u") or "").strip()
            h = r.get("h") or ""
            k2 = (u, h)               # 同一路组播在不同网关上，是两条独立线路
            if not u or k2 in seen:
                continue
            seen.add(k2)
            if h not in used_h:
                used_h.add(h); uniq.append(r)
            else:
                rest.append(r)
        picked = uniq[:cap]
        if len(picked) < cap:
            picked += rest[:cap - len(picked)]
        out.extend(picked)
    return out


def write_proxy(rows, path: Path, pool=None) -> int:
    """中转订阅：把每条地址改写成经本服务器转发。

    地址形式 /mcast/<网关编号>/rtp/<组播IP:端口>，比 /mcast/play?u=http%3A%2F%2F…
    短一半以上（106 字符 → 约 58 字符），机顶盒不会截断。
    """
    # pool：该频道的全部已知源（含未验通的），用来把每频道补到 10 条；
    # rows 是刚验通的，优先排在前面。口径与 checked.m3u 一致：验流只排顺序，不删源。
    src = list(rows)
    if pool:
        keys = {_u_key((r.get("u") or "").strip()) for r in rows} - {None}
        have = {(r.get("n"), (r.get("u") or "").strip(), r.get("h") or "") for r in src}
        for r in pool:
            u = (r.get("u") or "").strip()
            if keys and _u_key(u) not in keys:      # 只补同一路组播的其它网关
                continue
            k = (r.get("n"), u, r.get("h") or "")
            if k not in have:
                have.add(k)
                src.append(r)
    ids = _node_ids(src)
    prefer = {(r.get("u") or "").strip() for r in rows}
    _gws = {}
    for r in src:
        _k2 = _u_key((r.get("u") or "").strip())
        if not _k2:
            continue
        _h2 = r.get("h") or ""
        if _h2 and _h2 not in _gws.setdefault(_k2, []):
            _gws[_k2].append(_h2)
    seen, out = set(), [_el.header() if _el else "#EXTM3U"]
    for r in pick_lines(src, LINES_PER_CH, prefer=prefer):
        name = r.get("n") or ""
        u = (r.get("u") or "").strip()
        key = (name, u, r.get("h") or "")
        if key in seen or not u:
            continue
        seen.add(key)
        _key = _u_key(u)
        _k = 0
        if _key:
            try:
                _k = _gws[_key].index(r.get("h") or "")
            except Exception:
                _k = 0
        _a = (_el.attrs(name) if _el else "")
        out.append(f'#EXTINF:-1 {_a + " " if _a else ""}group-title="{r.get("g") or ""}",{name}')
        out.append(_short(ids, r.get("h") or "", u, _k))
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return len(out) // 2


def write_m3u(rows, path: Path) -> int:
    seen, out = set(), [_el.header() if _el else "#EXTM3U"]
    for r in rows:
        name = r.get("n") or ""
        key = (name, (r.get("u") or "").strip())
        if key in seen:
            continue
        seen.add(key)
        _a = (_el.attrs(name) if _el else "")
        out.append(f'#EXTINF:-1 {_a + " " if _a else ""}group-title="{r.get("g") or ""}",{name}')
        out.append(r["u"])
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return len(seen)


async def main_async(args):
    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    rows = [c for c in idx.get("channels") or [] if (c.get("t") or "multicast") == "multicast"]
    meta = {n["h"]: n for n in idx.get("nodes") or []}

    # 809899 外部库也纳入验流与订阅：两边的网关一起测，谁好用谁上
    try:
        ext = json.loads(Path("/opt/mcast-api/data/ext_index.json").read_text(encoding="utf-8"))
        # 人工补源单独存一个文件：ext_index 每 6 小时被 ext_fetch 全量重写，
        # 直接往里加会被覆盖掉（江西地市频道就是靠它补的第二来源）
        try:
            _man = json.loads(Path("/opt/mcast-api/data/manual_sources.json").read_text(encoding="utf-8"))
            for _k in ("nodes", "channels"):
                if _man.get(_k):
                    ext.setdefault(_k, []).extend(_man[_k])
            print(f"并入人工补源 {len(_man.get('channels') or [])} 条", flush=True)
        except FileNotFoundError:
            pass
        have = {(c.get("h"), (c.get("u") or "").strip()) for c in rows}
        extra = 0
        for c in ext.get("channels") or []:
            u = (c.get("u") or "").strip()
            if not u or (c.get("h"), u) in have:
                continue
            rows.append({"h": c.get("h"), "n": c.get("n"), "u": u,
                         "g": c.get("g"), "t": "multicast"})
            extra += 1
        for n in ext.get("nodes") or []:
            meta.setdefault(n["h"], {"h": n["h"], "p": "", "pn": n.get("region") or "",
                                     "isp": "", "ext": True})
        if extra:
            print(f"并入外部库 {extra} 条地址", flush=True)
    except Exception as e:
        print(f"外部库跳过：{type(e).__name__}", flush=True)

    # 先把频道名归一化（CCTV1-综合 / CCTV1高清 → CCTV1），否则
    # 「每频道≥3条」的判定会按原始名字算，把同一频道拆成好几份，全都不够 3 条
    try:
        import tplmap as _tm
        rows = _tm.regroup(rows)
        print(f"频道名归一化：{len({r.get('n') for r in rows})} 个标准频道", flush=True)
    except Exception as e:
        print(f"归一化跳过：{type(e).__name__}", flush=True)
    for r in rows:
        m = meta.get(r["h"], {})
        r["_p"] = (m.get("p") or "??").upper()
    all_rows = list(rows)          # 全量源：补线路用，验流裁剪不影响它

    # 2026-11-21：每小时一轮，但不再全量验。只验「上轮可播」+ 每台网关抽 2 条探活，
    # 其余新源留给每天 04:00 的 --full 那一轮，耗时从 52 秒降到 10 秒出头。
    if not getattr(args, "full", False):
        import time as _t
        _now = _t.time()
        prev = live_set()                      # 上轮可播：必验，保证在播的线不断
        # 2026-11-26：人工补源每次必验。它们大多是新加的第二来源，不在 live 里，
        # 按分片轮转要等 6 小时才轮到，期间 gen_public 看不到它、频道就是缺的。
        # 只有几条，成本可以忽略。
        try:
            _man = json.loads(Path("/opt/mcast-api/data/manual_sources.json").read_text(encoding="utf-8"))
            for _c in _man.get("channels") or []:
                if (_c.get("u") or "").strip():
                    prev.add(_c["u"].strip())
        except FileNotFoundError:
            pass
        try:
            _us = load_urlstate()
            for u, v in _us.items():
                # 近 12h 成功过、且没有连续两次失败 → 进复验队列（抖动一两次的先降频）
                if (_now - (v.get("last_ok") or 0) < P0_WIN
                        and (v.get("fails") or 0) < 2):
                    prev.add(u)
        except Exception:
            pass
        seen_u = set()
        keep = []
        for r in rows:
            u = (r.get("u") or "").strip()
            if u in prev and u not in seen_u:
                seen_u.add(u)
                keep.append(r)

        if getattr(args, "live_only", False):
            print(f"仅复验在播源 {len(keep)} 条（高峰补跑）", flush=True)
            rows = keep
        else:
            sh = args.shard if getattr(args, "shard", -1) >= 0 else int(_now // 3600) % max(1, SHARDS)
            rot = []
            for r in rows:
                u = (r.get("u") or "").strip()
                if u and u not in seen_u and _shard_of(u) == sh:
                    seen_u.add(u)
                    rot.append(r)
            # 死网关复活探测：连续失败≥3 且从未成功过的网关，每轮抽 2 条试一下。
            # 通了当轮就进 good → 下轮自动进 P0；不通也不占太多时间。
            probe = []
            try:
                st_n = json.loads(STATE.read_text(encoding="utf-8"))
            except Exception:
                st_n = {}
            if st_n:
                byh = {}
                for r in all_rows:
                    byh.setdefault(r["h"], []).append(r)
                in_rows = {r["h"] for r in keep} | {r["h"] for r in rot}
                for h, v in st_n.items():
                    if v.get("fails", 0) < 3 or v.get("last_ok") or h in in_rows:
                        continue
                    for r in (byh.get(h) or [])[:2]:
                        u = (r.get("u") or "").strip()
                        if u and u not in seen_u:
                            seen_u.add(u)
                            probe.append(r)
            print(f"分片验流 {sh}/{SHARDS}：在播复验 {len(keep)} + 轮转 {len(rot)}"
                  f" + 死网关探测 {len(probe)} = {len(keep) + len(rot) + len(probe)}/{len(rows)}",
                  flush=True)
            rows = keep + rot + probe

    if args.no_verify:
        # 不验流，但仍要剔除已知失效的网关（按上次验流结论），否则会把死链写进订阅
        dead = set()
        try:
            st = json.loads(Path("/opt/mcast-api/data/nodes_state.json").read_text(encoding="utf-8"))
            import time as _t
            _now = _t.time()
            dead = set()
            for h, v in st.items():
                if v.get("fails", 0) < 3:
                    continue
                lo = str(v.get("last_ok") or "")
                try:
                    import datetime as _dt
                    ts = _dt.datetime.fromisoformat(lo).timestamp()
                except Exception:
                    ts = 0
                if _now - ts > 7200:      # 2 小时内有成功记录的不算死
                    dead.add(h)
        except Exception:
            pass
        liv = live_set()
        dec = set()
        try:
            dec = set(json.loads(DECODABLE.read_text(encoding="utf-8")))
        except Exception:
            dec = set()
        play = set()
        try:
            play = set(json.loads(PLAYABLE.read_text(encoding="utf-8")))
        except Exception:
            play = set()
        def keep(r, need_play):
            u = (r.get("u") or "").strip()
            if r.get("h") in dead or (liv and u not in liv):  # decodable 仅作补充，不再硬性拦截
                return False
            return (u in play) if need_play else True

        fast = [r for r in rows if keep(r, True)]            # 实测达标
        slow = [r for r in rows if keep(r, False)]           # 能解码，作备用
        hist = [r for r in rows if (r.get("u") or "").strip() in dec]   # 历史验过可解码的
        good = compose_lines(fast, slow, LINES_PER_CH, extra=hist, floor=3)
        print(f"跳过验流，按上次结论剔除 {len(rows) - len(good)} 条，保留 {len(good)} 条", flush=True)
    else:
        t0 = time.time()
        # 2026-11-29：出口被云侧限速到 1Mbps 时，一轮验流就能把 1300 条订阅打到 180 条
        # （好线路全部超时被判死，fails 累加后下一轮还排不进复验队列）。
        # 这里做熔断：本轮可播数不足上轮在播数 60% 就认定验流环境异常，沿用上轮结论，
        # 不写 live_urls、不累加 fails，等带宽恢复后自然回到正常。
        try:
            _prev_live = live_set()
        except Exception:
            _prev_live = set()
        good, hosts, alive_hosts = await verify(rows, args.workers, cap=None)
        print(f"验流：{len(good)}/{len(rows)} 条可播，网关 {alive_hosts}/{hosts} 台，{time.time() - t0:.0f}s", flush=True)
        _tripped = (len(_prev_live) >= int(os.environ.get("MCAST_MIN_LIVE", "800"))
                    and len(good) < len(_prev_live) * float(os.environ.get("MCAST_TRIP_RATIO", "0.6")))
        if _tripped:
            _g = [r for r in rows if (r.get("u") or "").strip() in _prev_live]
            print(f"⚠️ 验流熔断：本轮 {len(good)} 条 vs 上轮 {len(_prev_live)} 条，"
                  f"疑似出口/上游异常，沿用上轮 {len(_g)} 条，不更新状态", flush=True)
            good = _g or good
            st = load_urlstate()
            stable = good
        else:
            update_state(rows, good)
            write_live(good)
            st = update_urlstate(good, rows)
            try:
                _old = dict(load_lat())
                for r in good:
                    u = (r.get("u") or "").strip()
                    if u in _LAT:
                        _old[u] = _LAT[u]
                _now2 = time.time()
                _old = {u: v for u, v in _old.items()
                        if _now2 - ((st.get(u) or {}).get("last_ok") or 0) < 86400}
                LAT.write_text(json.dumps(_old, ensure_ascii=False), encoding="utf-8")
                print(f"测速耗时落盘 {len(_old)} 条（本轮新增 {len(_LAT)}）", flush=True)
            except Exception as e:
                print(f"耗时落盘跳过：{type(e).__name__}", flush=True)
            stable = pick_stable(rows, good, st)
        print(f"稳定线路：{len(stable)}/{len(good)} 条（连续≥{STABLE_STREAK} 次、{FRESH_MIN} 分钟内）", flush=True)
        good = stable or good

    # 记录每台网关"刚刚验活"的那条地址（仅验流那一轮写）
    best = {}
    for r in good:
        best.setdefault(r["h"], r["u"])
    if not args.no_verify:
        try:
            Path("/opt/mcast-api/data/best.json").write_text(
                json.dumps(best, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            pass

    try:
        sys.path.insert(0, "/opt/mcast-api")
        import tplmap
        good = tplmap.regroup(good)  # 按分组模板整理

        print(f"按模板归组：{len({g['g'] for g in good})} 个分组", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"模板归组跳过：{type(e).__name__}", flush=True)

    # 2026-11-22：验流后优质线路排最前——同频道内按实测速率降序（无测速记录的排后）
    try:
        _sp = json.loads(SPEED.read_text(encoding="utf-8"))
    except Exception:
        _sp = {}
    _lat = dict(load_lat())
    _lat.update(_LAT)
    _kk = _sp_key(_sp, _lat)
    _g2 = {}
    for r in good:
        _g2.setdefault(r.get("n") or "", []).append(r)
    good = [r for arr in _g2.values()
            for r in sorted(arr, key=lambda r: _kk((r.get("u") or "").strip()))]
    OUT.mkdir(parents=True, exist_ok=True)
    n = write_m3u(good, OUT / "all.m3u")
    # 2026-11-26 不再用 pool 补未验通的源。原来 pool=all_rows 是为了「每频道凑 10 条」，
    # 代价是把这一轮明确验不过的地址也写进中转订阅——用户点开就是黑屏。
    # 现在口径统一：中转订阅里只出现本轮验通的线路，不足 10 条就少发几条。
    write_proxy(good, OUT / "proxy.m3u", pool=None)
    print(f"  all.m3u {n} 个频道", flush=True)

    by_prov: dict[str, list] = {}
    for r in good:
        by_prov.setdefault(r["_p"], []).append(r)
    for code, rs in sorted(by_prov.items(), key=lambda x: -len(x[1])):
        if len(rs) < 5:
            continue
        n = write_m3u(rs, OUT / f"{code.lower()}.m3u")
        print(f"  {code.lower()}.m3u {n} 个频道", flush=True)

    (OUT / "index.json").write_text(json.dumps(
        {"generated_at": idx.get("generated_at"),
         "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
         "streams": len(good),
         "files": {p.stem: p.stat().st_size for p in OUT.glob("*.m3u")}},
        ensure_ascii=False, indent=1), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=300)
    ap.add_argument("--full", action="store_true", help="全量验流（默认增量：上轮可播 + 网关探活）")
    ap.add_argument("--no-verify", action="store_true",
                    help="只重建订阅，不验流（每 10 分钟用这个，秒级完成）")
    ap.add_argument("--shard", type=int, default=-1,
                    help="只验第 N 片未覆盖源；-1=按当前小时自动轮转")
    ap.add_argument("--live-only", action="store_true",
                    help="只复验在播源（晚高峰半小时补跑用，最快）")
    args = ap.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
