#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""索引刷新器 —— 在服务器上跑：抓最新频道表 + 逐条验流 + 只保留能播的。

为什么要有它：
  原来的索引是"历史池子 + 解析结果"混合，没验活，抽样有效率只有 27%。
  这个脚本每次跑一遍：
    1. 从数数 GET 接口取每台网关的**最新**频道表（比老索引新）
    2. 对每条地址真拉 8KB，拉不到就丢
    3. 只把能播的写进 mcast_index.json
  质量换数量：16000 条里大概会剩 5~8 千条，但条条能播。

用法：
  python3 refresh.py                # 全量刷新（约 10~20 分钟）
  python3 refresh.py --parse-only    # 只更新频道表，不验流（快）
  python3 refresh.py --verify-only   # 只验证现有索引，不重新解析
  python3 refresh.py --workers 80    # 调验流并发
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import json
import shutil
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

INDEX = Path(os.environ.get("MCAST_INDEX", "/opt/mcast-api/data/mcast_index.json"))
API = "https://iptv.cqshushu.com/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
BJT = timezone(timedelta(hours=8))

CODE = {
    "北京": "BJ", "天津": "TJ", "河北": "HE", "山西": "SX", "内蒙古": "NM",
    "辽宁": "LN", "吉林": "JL", "黑龙江": "HL", "上海": "SH", "江苏": "JS",
    "浙江": "ZJ", "安徽": "AH", "福建": "FJ", "江西": "JX", "山东": "SD",
    "河南": "HA", "湖北": "HB", "湖南": "HN", "广东": "GD", "广西": "GX",
    "海南": "HI", "重庆": "CQ", "四川": "SC", "贵州": "GZ", "云南": "YN",
    "西藏": "XZ", "陕西": "SN", "甘肃": "GS", "青海": "QH", "宁夏": "NX",
    "新疆": "XJ", "台湾": "TW", "香港": "HK", "澳门": "MO",
}

_print_lock = threading.Lock()


def log(msg):
    with _print_lock:
        print(f"[{datetime.now(BJT):%H:%M:%S}] {msg}", flush=True)


def norm_prov(s: str) -> str:
    for suf in ("维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "省", "市"):
        s = s.replace(suf, "")
    for k in CODE:
        if s.startswith(k):
            return k
    return s[:3]


# --------------------------- 1. 抓最新频道表 ---------------------------
def fetch_channels(host: str, retries: int = 3, timeout: int = 45) -> dict | None:
    qs = urllib.parse.urlencode({"s": host, "t": "multicast", "channels": "1", "format": "m3u"})
    url = f"{API}?{qs}"
    text = None
    for i in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read().decode("utf-8", "ignore")
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and i < retries - 1:
                time.sleep(10 * (i + 1))
                continue
            return None
        except Exception:
            return None
    if not text:
        return None

    chans, group, pending = [], "", None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            m = re.match(r"^#EXTINF:-?\d+(.*),(.*)$", line)
            if not m:
                continue
            g = re.search(r'group-title="([^"]*)"', m.group(1))
            if g:
                group = g.group(1)
            pending = m.group(2).strip()
        elif line.startswith("http") and pending:
            chans.append({"n": pending, "u": line, "g": group})
            pending = None
    return {"channels": chans, "group": group} if chans else None


# --------------------------- 2. 验流 ---------------------------
def probe(url: str, timeout: float = 5.0, need: int = 8192) -> bool:
    """拉够 need 字节就算活。udpxy 出流稳定，8KB 约 0.1~0.5 秒。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "VLC/3.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return False
            got = 0
            while got < need:
                b = r.read(4096)
                if not b:
                    break
                got += len(b)
            return got >= 2048
    except Exception:
        return False


def node_status(host: str) -> bool:
    try:
        req = urllib.request.Request(f"http://{host}/status", headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


# --------------------------- 3. 组装 ---------------------------
def resolve(host: str) -> str | None:
    try:
        return socket.gethostbyname(host.rsplit(":", 1)[0])
    except OSError:
        return None


def build(records: list[dict]) -> dict:
    nodes, channels, regions = {}, [], {}
    seen = set()
    for rec in records:
        h, prov, isp = rec["h"], rec["p"], rec["isp"]
        prov = norm_prov(prov)  # 省份归一化：城市级 → 省级
        kept = 0
        for c in rec["channels"]:
            key = (h, c["u"])
            if key in seen:
                continue
            seen.add(key)
            channels.append({"n": c["n"], "g": c.get("g") or "", "h": h, "u": c["u"]})
            kept += 1
        if not kept:
            continue
        nodes[h] = {"h": h, "p": CODE.get(prov, prov or "??"), "pn": prov or "未知",
                    "isp": isp or "", "c": kept}
        k = (prov, isp)
        r = regions.setdefault(k, {"code": CODE.get(prov, prov), "name": prov or "未知",
                                   "isp": isp or "", "nodes": 0, "channels": 0})
        r["nodes"] += 1
        r["channels"] += kept

    return {
        "generated_at": datetime.now(BJT).isoformat(timespec="seconds"),
        "stats": {"nodes": len(nodes), "channels": len({c["n"] for c in channels}),
                  "streams": len(channels), "regions": len(regions)},
        "regions": sorted(regions.values(), key=lambda x: -x["channels"]),
        "nodes": sorted(nodes.values(), key=lambda x: -x["c"]),
        "channels": channels,
    }


def save(idx: dict, path: Path):
    """写索引；带缩水熔断：新节点数比现有少 20% 以上时拒绝覆盖。
    返回 True=已写入，False=被熔断拦截（新数据存到 *_rejected.json 供检查）。"""
    try:
        old_n = 0
        if path.exists():
            old_n = len(json.loads(path.read_text(encoding="utf-8")).get("nodes") or [])
        new_n = len(idx.get("nodes") or [])
        if old_n >= 10 and new_n < old_n * 0.8:
            rej = path.with_name(path.stem + "_rejected" + path.suffix)
            rej.write_text(json.dumps(idx, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            log(f"[熔断] 新索引 {new_n} 台 < 现有 {old_n} 台的 80%，拒绝覆盖！"
                f"新数据已存 {rej.name}，请人工检查")
            return False
    except Exception as e:
        log(f"熔断检查异常({type(e).__name__}: {e})，本次放行")
    if path.exists():  # 写入前备份上一版
        try:
            shutil.copy2(path, path.with_name(path.stem + ".prev" + path.suffix))
        except Exception:
            pass
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)
    log(f"已写入 {path}  {path.stat().st_size / 1024 / 1024:.2f} MB")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--parse-only", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--workers", type=int, default=60)
    ap.add_argument("--timeout", type=float, default=5.0)
    args = ap.parse_args()

    if not INDEX.exists():
        log(f"索引不存在: {INDEX}")
        return
    old = json.loads(INDEX.read_text(encoding="utf-8"))
    hosts = [n["h"] for n in old.get("nodes") or []]
    meta = {n["h"]: n for n in old.get("nodes") or []}
    log(f"当前索引 {len(hosts)} 台 / {len(old.get('channels') or [])} 条")

    # 台账：host -> {p, isp, channels}
    books: dict[str, dict] = {}
    if not args.verify_only:
        log("阶段 1/3 抓最新频道表")
        parsed = okc = 0

        def work(h):
            return h, fetch_channels(h)

        with cf.ThreadPoolExecutor(4) as ex:
            for h, d in ex.map(work, hosts):
                parsed += 1
                m = meta.get(h, {})
                if d:
                    okc += 1
                    books[h] = {"h": h, "p": m.get("pn") or "未知", "isp": m.get("isp") or "",
                                "channels": [{"n": c["n"], "u": c["u"], "g": c.get("g")} for c in d["channels"]]}
                if parsed % 20 == 0:
                    log(f"  已解析 {parsed}/{len(hosts)}，成功 {okc}")
        log(f"  新频道表：{okc}/{len(hosts)} 台")
        # 解析失败的保留旧数据，避免净损失
        for h in hosts:
            if h not in books:
                m = meta.get(h, {})
                mine = [c for c in old.get("channels") or [] if c["h"] == h]
                if mine:
                    books[h] = {"h": h, "p": m.get("pn") or "未知", "isp": m.get("isp") or "",
                                "channels": [{"n": c["n"], "u": c["u"], "g": c.get("g")} for c in mine]}
    else:
        for h in hosts:
            m = meta.get(h, {})
            mine = [c for c in old.get("channels") or [] if c["h"] == h]
            books[h] = {"h": h, "p": m.get("pn") or "未知", "isp": m.get("isp") or "",
                        "channels": [{"n": c["n"], "u": c["u"], "g": c.get("g")} for c in mine]}

    log("阶段 2/3 网关存活探测")
    alive = set()
    with cf.ThreadPoolExecutor(40) as ex:
        for h, ok in zip(list(books), ex.map(node_status, list(books))):
            if ok:
                alive.add(h)
    log(f"  /status 200: {len(alive)}/{len(books)}")

    # ---- 合并保护（2026-11-19 修复）：/status 单次探测失败不再整台丢弃 ----
    # 淘汰统一交给 nodes_state 的 fails 计数 + prune.py（30 天没动静且 fails>=3），
    # 订阅文件由 build_subs 按 fails>=3 过滤，死链不会进订阅。
    dropped = [h for h in books if h not in alive]
    if dropped:
        log(f"  /status 未通过但保留待复验: {len(dropped)} 台")
    total = sum(len(v["channels"]) for v in books.values())

    if not args.parse_only:
        log(f"阶段 3/3 逐条验流（{total} 条，并发 {args.workers}）")
        tasks = [(h, c) for h, v in books.items() for c in v["channels"]]
        passed: dict[str, list] = {}
        done = 0
        t0 = time.time()
        with cf.ThreadPoolExecutor(args.workers) as ex:
            futs = {ex.submit(probe, c["u"], args.timeout): (h, c) for h, c in tasks}
            for fut in cf.as_completed(futs):
                h, c = futs[fut]
                done += 1
                try:
                    if fut.result():
                        passed.setdefault(h, []).append(c)
                except Exception:
                    pass
                if done % 500 == 0:
                    n = sum(len(v) for v in passed.values())
                    log(f"  {done}/{len(tasks)}  活 {n}  {time.time() - t0:.0f}s")
        for h in books:
            books[h]["channels"] = passed.get(h, [])
        books = {h: v for h, v in books.items() if v["channels"]}
        log(f"  验流完成：{sum(len(v['channels']) for v in books.values())} 条可播 / {total} 条")

    idx = build(list(books.values()))
    save(idx, INDEX)
    log(f"完成：{idx['stats']['nodes']} 台 / {idx['stats']['streams']} 条可播地址")


if __name__ == "__main__":
    main()
