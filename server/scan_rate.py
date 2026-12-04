#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可持续播放性检测：短窗真实吞吐，低于阈值的降级为备用线路。

现象：网关能出流、也有参数集，但被多人共用，实际只给你 0.2~2 Mbps，
而流本身要 8 Mbps —— 播放器缓冲几秒就卡死，用户看到的就是"播不了"。

2026-11-24 降流量改造（按站长要求定版）：
  1. 采样窗 2.5s（--secs）：单条流量约 -37%；
  2. 每频道只测最快的 --top 3 条（"3 条高清源"），其余沿用上一轮结论，不重复拉流；
  3. 结果按 URL 落盘 rate_state.json，未测到的沿用历史速率，订阅排序不丢数据；
  4. 稳态口径：跳过 --warmup 秒慢启动再折算速率，短窗也不会低估带宽。
"""
import argparse, asyncio, json, os, time
from datetime import datetime
from pathlib import Path

D = Path(os.environ.get("MCAST_DATA", "/opt/mcast-api/data"))   # 测试时可指向副本
DEC = D / "decodable.json"
OUT = D / "playable.json"
SPEED = D / "url_speed.json"
STATE = D / "rate_state.json"

AP = argparse.ArgumentParser()
AP.add_argument("--secs", type=float, default=2.5)     # 单条采样窗口
AP.add_argument("--warmup", type=float, default=0.8)   # 慢启动跳过量
AP.add_argument("--top", type=int, default=3)          # 每频道最多测几条
AP.add_argument("--conc", type=int, default=40)
AP.add_argument("--ttl", type=float, default=12 * 3600)  # 多旧的结论还算"快"
AP.add_argument("--full", action="store_true")         # 忽略 --top，全量测
AP.add_argument("--limit", type=int, default=0)        # 只测前 N 条（调试用）
args = AP.parse_args()

# 按时段调阈值：白天网络空闲，宽松多给频道；晚高峰拥挤，严格只留跑得动的。
_h = datetime.now().hour
if 8 <= _h < 18:
    MIN_MBPS = 2.0      # 白天：宽松
elif 18 <= _h < 24:
    MIN_MBPS = 4.0      # 晚高峰：严格
else:
    MIN_MBPS = 3.0      # 深夜：居中


async def rate(url, sem):
    """返回 (url, mbps, 收到字节, 耗时)。mbps 用稳态段折算。"""
    async with sem:
        t0 = time.time(); got = 0
        warm_b = None; warm_t = 0.0
        try:
            rest = url.split("://", 1)[1]
            hostport, _, path = rest.partition("/")
            host, _, port = hostport.partition(":")
            rd, wr = await asyncio.wait_for(asyncio.open_connection(host, int(port or 80)), 6.0)
            wr.write((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\n"
                      "User-Agent: VLC/3.0\r\nConnection: close\r\n\r\n").encode())
            await asyncio.wait_for(wr.drain(), 6.0)
            while time.time() - t0 < args.secs:
                c = await asyncio.wait_for(rd.read(65536), 6.0)
                if not c:
                    break
                got += len(c)
                el = time.time() - t0
                if warm_b is None and el >= args.warmup:
                    warm_b, warm_t = got, el
            wr.close()
        except Exception:
            pass
        el = time.time() - t0
        # 窗口太短或还没走出慢启动：退回整窗平均，避免算出虚高速率
        if warm_b is None or el <= warm_t + 0.3:
            eff_b, eff_t = got, el
        else:
            eff_b, eff_t = got - warm_b, el - warm_t
        return url, eff_b * 8 / max(eff_t, 0.01) / 1e6, got, el


def load(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def name_map():
    """URL → 频道名，用于按频道限额取样。"""
    m = {}
    for fn in ("mcast_index.json", "mcast_extra.json", "ext_index.json"):
        for c in (load(D / fn, {}) or {}).get("channels") or []:
            u = (c.get("u") or "").strip()
            if u:
                m.setdefault(u, c.get("n") or u)
    return m


def pick_targets(urls, st):
    """每频道只取实测最快的 --top 条（"高清源"口径），不做轮换。"""
    nm = name_map()
    groups = {}
    for u in urls:
        groups.setdefault(nm.get(u, u), []).append(u)
    out = []
    for _, arr in groups.items():
        if args.full or len(arr) <= args.top:
            out.extend(arr)
            continue
        arr.sort(key=lambda u: (-float(st.get(u, {}).get("m", -1)),
                                -float(st.get(u, {}).get("t", 0))))
        out.extend(arr[:args.top])
    return out, len(groups)


async def main():
    urls = [u.strip() for u in (load(DEC, []) or []) if u and u.strip()]
    st = load(STATE, {}) or {}
    now = time.time()

    # 先清掉已不在候选里的、以及 30 天没动过的记录
    cur = set(urls)
    if not st:   # 首次上线：从旧 url_speed 继承速率，第一条就能挑到真快的，不至于全随机
        for u, m in (load(SPEED, {}) or {}).items():
            if u in cur and float(m) > 0:
                st[u] = {"m": float(m), "t": now - 7200, "b": 0}
        if st:
            print(f"  rate_state 初始化：继承 {len(st)} 条历史速率", flush=True)
    for u in list(st):
        if u not in cur or now - float(st[u].get("t", 0)) > 30 * 86400:
            st.pop(u, None)

    targets, nch = pick_targets(urls, st)
    if args.limit:
        targets = targets[:args.limit]
    t0 = time.time()
    sem = asyncio.Semaphore(args.conc)
    res = await asyncio.gather(*(rate(u, sem) for u in targets))
    dt = time.time() - t0

    bytes_got = 0
    for u, m, got, _el in res:
        bytes_got += got
        # 收到 0 字节 = 这条确定拉不动，记 0 让排序沉底，不再保留虚高旧值
        st[u] = {"m": round(m, 2), "t": time.time(), "b": got}
    try:
        STATE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"rate_state 写入失败：{e}")

    play = [u for u in urls
            if (v := st.get(u)) and float(v.get("m", 0)) >= MIN_MBPS
            and time.time() - float(v.get("t", 0)) < args.ttl]
    play.sort(key=lambda u: -float(st[u]["m"]))
    OUT.write_text(json.dumps(play, ensure_ascii=False), encoding="utf-8")
    # 每条地址的实测速率都留着，订阅按它排序（不只看是否达标）
    try:
        SPEED.write_text(json.dumps({u: round(float(v["m"]), 1) for u, v in st.items()
                                     if float(v.get("m", 0)) > 0}, ensure_ascii=False),
                         encoding="utf-8")
    except Exception:
        pass

    mb = [m for _u, m, g, _e in res if g > 0]
    mb.sort()
    avg = round(bytes_got / max(len(res), 1) / 1e6, 2)
    med = round(mb[len(mb) // 2], 2) if mb else 0
    print(f"[{_h:02d} 时] 门槛 {MIN_MBPS} Mbps｜测 {len(targets)}/{len(urls)} 条"
          f"（{nch} 个频道，每频道≤{args.top}）｜{dt:.0f}s｜流量 {bytes_got / 1e6:.0f}MB"
          f"（均 {avg}MB/条）｜中位 {med} Mbps", flush=True)
    print(f"  可发（{args.ttl / 3600:.0f}h 内达标）{len(play)}/{len(urls)} 条", flush=True)
    for u in play[:8]:
        print(f"  {st[u]['m']:5.2f} Mbps  {u}", flush=True)


asyncio.run(main())
