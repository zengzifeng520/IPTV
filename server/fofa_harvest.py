#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FOFA 采集源（支持官方 API 与第三方中转 key，2026-11-22）。

配置：/opt/mcast-api/fofa_relay.json
  {"base": "https://fofa.info/api/v1/search/all",   // 或中转地址
   "key": "xxxxxxxx",
   "size": 100, "pages": 1}

兼容两种返回：
  官方/多数中转：{"error":false,"results":[["1.2.3.4","8888"], ...]}
  部分中转：   {"code":0,"data":[{"ip":"1.2.3.4","port":8888}, ...]}

用法：python3 fofa_harvest.py --test         # 只查 1 页看通不通
      python3 fofa_harvest.py --pages 2     # 落盘候选到 /opt/mcast-api/data/fofa_hosts.json
"""
import argparse, base64, json, os, sys, time
from pathlib import Path

import requests

CONF = Path(os.environ.get("FOFA_CONF", "/opt/mcast-api/fofa_relay.json"))
OUT = Path("/opt/mcast-api/data/fofa_hosts.json")
CURSOR = Path("/opt/mcast-api/data/fofa_cursor.json")
QUERY = 'body="udpxy" && country="CN"'


def log(m):
    print("%s %s" % (time.strftime("%H:%M:%S"), m), flush=True)


def load_conf():
    try:
        c = json.loads(CONF.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not c.get("key") or not c.get("base"):
        return None
    return c


def _parse(d):
    """把多种返回结构统一成 [("ip","port")]"""
    rows = None
    if isinstance(d.get("results"), list):
        rows = d["results"]
    elif isinstance(d.get("data"), list):
        rows = d["data"]
    elif isinstance(d.get("data"), dict) and isinstance(d["data"].get("results"), list):
        rows = d["data"]["results"]
    out = []
    for x in rows or []:
        if isinstance(x, (list, tuple)) and len(x) >= 2:
            out.append((str(x[0]), str(x[1])))
        elif isinstance(x, dict) and x.get("ip"):
            out.append((str(x["ip"]), str(x.get("port") or "")))
    return out


def fofa_pages(pages=1, size=None, query=QUERY, cursor_key="default"):
    conf = load_conf()
    if not conf:
        log("未配置 /opt/mcast-api/fofa_relay.json（base + key），跳过 FOFA")
        return []
    base = conf["base"].rstrip("/")
    size = int(size or conf.get("size") or 100)
    cur = {}
    try:
        cur = json.loads(CURSOR.read_text(encoding="utf-8"))
    except Exception:
        pass
    page = int(cur.get(cursor_key, {}).get("page", 1))

    hosts = []
    for i in range(pages):
        p = page + i
        params = {
            "key": conf["key"],
            "qbase64": base64.b64encode(query.encode()).decode(),
            "size": size,
            "page": p,
            "fields": "ip,port",
        }
        if conf.get("email"):
            params["email"] = conf["email"]
        try:
            r = requests.get(base, params=params, timeout=30,
                             headers={"User-Agent": "Mozilla/5.0"})
            d = r.json()
        except Exception as e:  # noqa: BLE001
            log("  第 %d 页请求失败 %s" % (p, str(e)[:80]))
            break
        if d.get("error"):
            log("  第 %d 页错误 %s" % (p, str(d.get("errmsg") or d.get("message"))[:100]))
            break
        rows = _parse(d)
        log("  FOFA 第 %d 页 %d 条" % (p, len(rows)))
        hosts += ["%s:%s" % (ip, port) for ip, port in rows if ip and port]
        if len(rows) < size:
            page = 1                      # 到底了，下轮回到第一页
            cur[cursor_key] = {"page": page, "last": time.time()}
            CURSOR.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
            return hosts
    cur[cursor_key] = {"page": page + pages, "last": time.time()}
    CURSOR.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    return hosts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=1)
    ap.add_argument("--size", type=int, default=0)
    ap.add_argument("--query", default=QUERY)
    ap.add_argument("--test", action="store_true", help="只查一页，打印前几条")
    a = ap.parse_args()
    hosts = fofa_pages(1 if a.test else a.pages, a.size or None, a.query)
    log("共取到 %d 台" % len(hosts))
    if a.test:
        for h in hosts[:10]:
            print("  ", h)
        return
    old = []
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
    except Exception:
        pass
    allh = list(dict.fromkeys(old + hosts))
    OUT.write_text(json.dumps(allh, ensure_ascii=False), encoding="utf-8")
    log("累计候选 %d 台 -> %s" % (len(allh), OUT))


if __name__ == "__main__":
    main()
