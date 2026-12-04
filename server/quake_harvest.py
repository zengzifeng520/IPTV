#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 360 Quake 测绘数据发现 udpxy 网关，再解析频道 —— 完全替代"全网扫描"。

为什么不用自己扫：全网扫 4022/8080 要几千万个探测，阿里云当天就封号；
Quake 已经扫过了，一条 API 就能拿到 3 万多个国内的 udpxy。

流程：
  1. Quake 查询 `app:"udpxy" AND country_cn:"中国"` 翻 N 页
  2. 并发 GET /status 探活（1 秒级）
  3. 活着的用数数 GET 接口取全量频道表
  4. 写索引 + 状态库（first_seen / 存活天数）

用法：
  python3 quake_harvest.py --pages 3          # 抓 300 个候选
  python3 quake_harvest.py --pages 10 --parse-limit 300
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

INDEX = Path("/opt/mcast-api/data/mcast_index.json")
STATE = Path("/opt/mcast-api/data/nodes_state.json")
TOKEN_FILE = Path("/opt/mcast-api/.quake_token")
ACCOUNTS = Path("/opt/mcast-api/data/quake_accounts.json")
USAGE = Path("/opt/mcast-api/data/quake_usage.json")
CREDIT_PER_PAGE = 90      # 实测 100 条约 86~96 分
MONTHLY_BUDGET = 3000     # 月度额度用满，月底自然耗尽、次月 1 号重置
QUAKE = "https://quake.360.net/api/v3/search/quake_service"
CQ = "https://iptv.cqshushu.com/"
BJT = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0"


def log(m):
    print(f"[{datetime.now(BJT):%H:%M:%S}] {m}", flush=True)


CURSOR = Path("/opt/mcast-api/data/quake_cursor.json")
SEEN = Path("/opt/mcast-api/data/hosts_seen.json")
RETRY_FAIL_DAYS = 3      # 失败过的，3 天后再试
RETRY_OK_DAYS = 7        # 成功的，7 天内不再重复解析
DEAD_AFTER = 3           # 连续失败 3 次，一个月内不再碰


def load_seen() -> dict:
    try:
        return json.loads(SEEN.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_seen(d: dict):
    try:
        SEEN.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def worth_trying(h: str, seen: dict) -> bool:
    """去重核心：成功的 7 天内不碰，失败的 3 天内不碰，连续失败的彻底放弃。"""
    v = seen.get(h)
    if not v:
        return True
    now = time.time()
    if v.get("ok_at") and now - v["ok_at"] < RETRY_OK_DAYS * 86400:
        return False
    if v.get("tries", 0) >= DEAD_AFTER and not v.get("ok_at"):
        return False
    if v.get("try_at") and now - v["try_at"] < RETRY_FAIL_DAYS * 86400:
        return False
    return True


def load_cursor(key: str = "default") -> dict:
    path = CURSOR.with_name(f"quake_cursor_{key}.json")
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"offset": 0, "total": 0}


def save_cursor(c: dict, key: str = "default"):
    CURSOR.with_name(f"quake_cursor_{key}.json").write_text(
        json.dumps(c, ensure_ascii=False), encoding="utf-8")


def load_accounts() -> dict:
    try:
        return json.loads(ACCOUNTS.read_text(encoding="utf-8"))
    except Exception:
        return {"active": 0, "accounts": [{"id": "default", "name": "默认",
                                           "token": TOKEN_FILE.read_text(encoding="utf-8").strip(),
                                           "exhausted": False}]}


def save_accounts(d: dict):
    try:
        ACCOUNTS.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def month_key() -> str:
    return time.strftime("%Y-%m")


def load_usage() -> dict:
    try:
        d = json.loads(USAGE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    if d.get("month") != month_key():
        d = {"month": month_key(), "accounts": {}}     # 跨月自动归零
    d.setdefault("accounts", {})
    return d


def save_usage(d: dict):
    try:
        USAGE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def account_budget_left(acc_id: str) -> int:
    u = load_usage().get("accounts", {}).get(acc_id, {})
    return MONTHLY_BUDGET - u.get("credits", 0)


def spend_page(acc_id: str):
    d = load_usage()
    a = d["accounts"].setdefault(acc_id, {"pages": 0, "credits": 0})
    a["pages"] = a.get("pages", 0) + 1
    a["credits"] = a.get("credits", 0) + CREDIT_PER_PAGE
    save_usage(d)


def pick_account() -> tuple[str, str]:
    """挑一个本月还有额度的账号。

    优先级：当前 active（且有余量）→ 其他有余量的 → 都没有就返回空。
    这样三个账号的月度额度都会被吃满，用完自动跳过。
    """
    d = load_accounts()
    accs = d.get("accounts") or []
    if not accs:
        return "", TOKEN_FILE.read_text(encoding="utf-8").strip()
    idx = d.get("active", 0)
    order = [idx] + [i for i in range(len(accs)) if i != idx]
    for i in order:
        if i >= len(accs):
            continue
        a = accs[i]
        if a.get("exhausted") or a.get("status") == "pending_verify":
            continue
        if account_budget_left(a["id"]) < CREDIT_PER_PAGE:
            continue
        if i != idx:
            d["active"] = i
            save_accounts(d)
            log(f"切换到账号 {a['id']}（本月剩余 {account_budget_left(a['id'])} 分）")
        return a["id"], a["token"]
    return "", ""


def mark_exhausted(reason: str = ""):
    d = load_accounts()
    accs = d.get("accounts") or []
    if not accs:
        return
    i = d.get("active", 0)
    if i < len(accs):
        accs[i]["exhausted"] = True
        accs[i]["note"] = reason[:80]
        log(f"账号 {accs[i].get('id')} 已标记耗尽（{reason[:40]}）")
    save_accounts(d)


def quake_pages(pages: int, size: int = 100, query: str = 'app:"udpxy" AND country_cn:"中国"',
                cursor_key: str = "default") -> list[str]:
    """按游标轮转翻页：每次从上次停下的地方接着抓，抓到底再回到开头。"""
    acc_id, tok = pick_account()
    if not acc_id:
        log("三个账号本月额度都已用完，等 1 号自动恢复")
        return []
    left = account_budget_left(acc_id)
    if pages * CREDIT_PER_PAGE > left:
        pages = max(left // CREDIT_PER_PAGE, 0)
        log(f"账号 {acc_id} 本月剩 {left} 分，本轮降到 {pages} 页")
    if pages <= 0:
        return []
    cur = load_cursor(cursor_key)
    start = cur.get("offset", 0)
    out: list[str] = []
    for i in range(pages):
        p = start // size + i
        try:
            r = requests.post(QUAKE, timeout=40,
                              headers={"X-QuakeToken": tok, "Content-Type": "application/json"},
                              json={"query": query, "start": p * size, "size": size,
                                    "ignore_cache": True, "include": ["ip", "port"]})
            d = r.json()
            msg = str(d.get("message") or "")
            if "积分" in msg or "余额" in msg or str(d.get("code")) in ("q2002", "q1005", "600"):
                mark_exhausted(msg)
                acc_id, tok = pick_account()
                if not acc_id:
                    return out
                continue
            if d.get("code") not in (0, "0") and not d.get("data"):
                # q3005/q2001：太频繁或参数被拒，退避后重试一次
                log(f"  第 {p + 1} 页 {d.get('code')}，20 秒后重试")
                time.sleep(20)
                r = requests.post(QUAKE, timeout=40,
                                  headers={"X-QuakeToken": tok, "Content-Type": "application/json"},
                                  json={"query": query, "start": p * size, "size": size,
                                        "ignore_cache": True, "include": ["ip", "port"]})
                d = r.json()
            data = d.get("data") or []
            total = (d.get("meta") or {}).get("pagination", {}).get("total")
            log(f"  Quake 第 {p + 1}/{pages} 页 {len(data)} 条（库里共 {total}）")
            out += [f"{x['ip']}:{x['port']}" for x in data if x.get("ip") and x.get("port")]
            if data:
                spend_page(acc_id)
            total = total or 0
            if not data:
                break
        except Exception as e:  # noqa: BLE001
            log(f"  第 {p + 1} 页失败 {type(e).__name__}")
        time.sleep(10)   # 实测：连抓 4 页后第 5 页会报 q3005，10 秒间隔可完全避开

    total = cur.get("total") or 0
    nxt = start + pages * size
    if total and nxt >= total:
        nxt = 0

    log(f"  游标 {start} → {nxt}（池子 {total}）")
    return list(dict.fromkeys(out))


def status_ok(h: str) -> bool:
    try:
        r = requests.get(f"http://{h}/status", timeout=4, headers={"User-Agent": "curl/8"})
        return r.status_code == 200 and b"udpxy" in r.content[:3000].lower()
    except Exception:
        return False


def fetch_channels(h: str, retries: int = 3) -> list[dict] | None:
    url = f"{CQ}?{urllib.parse.urlencode({'s': h, 't': 'multicast', 'channels': '1', 'format': 'm3u'})}"
    for i in range(retries):
        try:
            r = requests.get(url, timeout=45, headers={"User-Agent": UA})
            if r.status_code == 429:
                time.sleep(12 * (i + 1))
                continue
            text = r.text
            break
        except Exception:
            if i == retries - 1:
                return None
            time.sleep(3)
    else:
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
    return chans or None


def guess_region(group: str) -> tuple[str, str]:
    g = (group or "").replace("组播", " ").split()
    prov = g[0] if g else "未知"
    isp = g[1] if len(g) > 1 else ""
    for suf in ("维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "省", "市"):
        prov = prov.replace(suf, "")
    return prov, isp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=3)
    ap.add_argument("--parse-limit", type=int, default=200, help="最多解析多少台活网关")
    ap.add_argument("--status-workers", type=int, default=60)
    ap.add_argument("--no-parse", action="store_true")
    ap.add_argument("--port", default="", help="只查某个端口的切片，例如 8888")
    args = ap.parse_args()

    if args.port:
        query = f'app:"udpxy" AND country_cn:"中国" AND port:"{args.port}"'
        key = f"port{args.port}"
        log(f"Quake 端口切片 {args.port}，取 {args.pages} 页")
    else:
        query = 'app:"udpxy" AND country_cn:"中国"'
        key = "default"
        log(f"Quake 综合查询，取 {args.pages} 页")
    hosts = quake_pages(args.pages, query=query, cursor_key=key)
    log(f"候选 {len(hosts)} 台")

    t0 = time.time()
    with ThreadPoolExecutor(args.status_workers) as ex:
        oks = [h for h, ok in zip(hosts, ex.map(status_ok, hosts)) if ok]
    log(f"/status 通过 {len(oks)}/{len(hosts)} 台，用时 {time.time() - t0:.0f}s")

    state = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    today = date.today().isoformat()

    if args.no_parse:
        return

    seen = load_seen()
    before = len(oks)
    oks = [h for h in oks if worth_trying(h, seen)]
    log(f"去重后待解析 {len(oks)} 台（过滤掉 {before - len(oks)} 台近期试过的）")

    parsed_path = Path("/opt/mcast-api/data/cq_parsed.json")
    parsed = set()
    if parsed_path.exists():
        try:
            parsed = set(json.loads(parsed_path.read_text(encoding="utf-8")))
        except Exception:
            parsed = set()
    fresh = [h for h in oks if h not in parsed]
    log(f"其中新面孔 {len(fresh)} 台（已解析过 {len(oks) - len(fresh)} 台跳过）")

    books, okc = [], 0
    todo = fresh[: args.parse_limit]
    log(f"解析频道 {len(todo)} 台（数数接口限流，约 1 台/秒）")
    for i, h in enumerate(todo, 1):
        chans = fetch_channels(h)
        stamp = datetime.now(BJT).strftime("%Y-%m-%d %H:%M")
        st = state.setdefault(h, {"first_seen": stamp, "last_ok": None, "fails": 0, "days": 0})
        if not chans:
            st["fails"] = st.get("fails", 0) + 1
            log(f"  [{i}/{len(todo)}] {h} ✗")
            continue
        okc += 1
        if not st.get("last_ok"):
            st["first_seen"] = datetime.now(BJT).strftime("%Y-%m-%d %H:%M")
        st["last_ok"] = datetime.now(BJT).isoformat(timespec="seconds")
        st["fails"] = 0
        st["days"] = (date.today() - date.fromisoformat(st["first_seen"][:10])).days + 1
        prov, isp = guess_region(chans[0].get("g") or "")
        books.append({"h": h, "p": prov, "isp": isp, "channels": chans})
        log(f"  [{i}/{len(todo)}] {h} ✓ {len(chans)} 频道 / {prov}{isp}")
        parsed.add(h)
        seen[h] = {"try_at": time.time(), "ok_at": time.time(),
                   "tries": seen.get(h, {}).get("tries", 0) + 1}
        time.sleep(1.2)

    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    parsed_path.write_text(json.dumps(sorted(parsed), ensure_ascii=False), encoding="utf-8")
    for h in todo:
        v = seen.setdefault(h, {"tries": 0})
        v["try_at"] = time.time()
        v["tries"] = v.get("tries", 0) + 1
    save_seen(seen)

    # 与现有索引合并（不丢旧数据，除非同一 host）
    old = []
    if INDEX.exists():
        try:
            o = json.loads(INDEX.read_text(encoding="utf-8"))
            meta = {n["h"]: n for n in o.get("nodes") or []}
            for h, n in meta.items():
                if any(b["h"] == h for b in books):
                    continue
                chans = [{"n": c.get("n"), "u": c.get("u"), "g": c.get("g")}
                         for c in o.get("channels") or [] if c.get("h") == h]
                if chans:
                    old.append({"h": h, "p": n.get("pn") or "未知", "isp": n.get("isp") or "",
                                "channels": chans})
        except Exception:
            pass

    sys.path.insert(0, "/opt/mcast-api")
    from refresh import build, save
    idx = build(books + old)
    save(idx, INDEX)
    log(f"完成：本次新解析 {okc} 台；索引 {idx['stats']['nodes']} 台 / {idx['stats']['streams']} 条")

    # 索引一变，立刻重建静态订阅（接口读索引是热加载，订阅文件需要重写）
    try:
        import subprocess
        t0 = time.time()
        subprocess.run([sys.executable, "/opt/mcast-api/build_subs.py", "--workers", "300"],
                       check=True, timeout=300)
        log(f"静态订阅已重建，{time.time() - t0:.0f}s")
    except Exception as e:  # noqa: BLE001
        log(f"重建订阅失败 {type(e).__name__}（10 分钟后的定时任务会补）")


if __name__ == "__main__":
    main()
