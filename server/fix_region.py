#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补齐 mcast_index 里残缺的省份：FOF/未知 → 真实省份。

背景：fofa_bulk 入库时把 p 写死成 "FOFA"，norm_prov 截成 "FOF"，
网站上这些网关没有省份、按省份筛选看不到，看着像"没上线"。

做法：
  1) 先用 ext_index.json 里同 host 的 region 补；
  2) 剩下的用 ip-api.com/batch 批量查（100 个 IP 一次）；
  3) 只改 nodes 的 p / pn，不动 channels，不改顺序。
"""
import json, os, shutil, time, urllib.request
from pathlib import Path

INDEX = Path("/opt/mcast-api/data/mcast_index.json")
EXT = Path("/opt/mcast-api/data/ext_index.json")

CODE = {
    "北京": "BJ", "天津": "TJ", "河北": "HE", "山西": "SX", "内蒙古": "NM",
    "辽宁": "LN", "吉林": "JL", "黑龙江": "HL", "上海": "SH", "江苏": "JS",
    "浙江": "ZJ", "安徽": "AH", "福建": "FJ", "江西": "JX", "山东": "SD",
    "河南": "HA", "湖北": "HB", "湖南": "HN", "广东": "GD", "广西": "GX",
    "海南": "HI", "重庆": "CQ", "四川": "SC", "贵州": "GZ", "云南": "YN",
    "西藏": "XZ", "陕西": "SN", "甘肃": "GS", "青海": "QH", "宁夏": "NX",
    "新疆": "XJ", "台湾": "TW", "香港": "HK", "澳门": "MO",
}
BAD = {"", "FOF", "FOFA", "未知", "??", "???"}


def norm(s: str) -> str:
    s = (s or "").strip()
    for suf in ("维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "省", "市"):
        s = s.replace(suf, "")
    for k in CODE:
        if s.startswith(k):
            return k
    return s


def lookup_batch(ips):
    """ip-api 批量（max 100/次）。返回 {ip: 省}。"""
    out = {}
    for i in range(0, len(ips), 100):
        chunk = ips[i:i + 100]
        body = json.dumps([{"query": ip, "fields": "query,regionName,country",
                            "lang": "zh-CN"} for ip in chunk]).encode()
        req = urllib.request.Request("http://ip-api.com/batch", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                rows = json.loads(r.read().decode("utf-8", "ignore"))
        except Exception as e:  # noqa: BLE001
            print("ip-api 失败", e)
            return out
        for x in rows:
            if isinstance(x, dict) and x.get("country") == "中国":
                p = norm(x.get("regionName") or "")
                if p:
                    out[x.get("query")] = p
        time.sleep(4.5)
    return out


def main():
    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    # ext 兜底
    ext_map = {}
    try:
        ext = json.loads(EXT.read_text(encoding="utf-8"))
        for n in ext.get("nodes") or []:
            h = n.get("h")
            rg = norm(n.get("region") or "")
            if h and rg and rg not in BAD:
                ext_map[h] = rg
    except Exception:
        pass

    todo = [n for n in idx.get("nodes") or [] if (n.get("pn") or "") in BAD or (n.get("p") or "") in BAD]
    print("待补省份节点 %d 台" % len(todo))
    fixed = 0
    need_api = []
    for n in todo:
        h = n["h"]
        rg = ext_map.get(h)
        if rg:
            n["pn"], n["p"] = rg, CODE.get(rg, rg)
            fixed += 1
    left = [n for n in todo if (n.get("pn") or "") in BAD]
    ips = []
    for n in left:
        ip = n["h"].rsplit(":", 1)[0]
        if ip.count(".") == 3 and ip not in ips:
            ips.append(ip)
    print("ext 补 %d 台；需查 IP %d 个" % (fixed, len(ips)))
    if ips:
        m = lookup_batch(ips)
        for n in left:
            ip = n["h"].rsplit(":", 1)[0]
            rg = m.get(ip)
            if rg:
                n["pn"], n["p"] = rg, CODE.get(rg, rg)
                fixed += 1
    print("共补 %d 台" % fixed)

    if fixed:
        shutil.copy2(INDEX, INDEX.with_name("mcast_index.json.bak-region"))
        tmp = INDEX.with_suffix(".tmp")
        tmp.write_text(json.dumps(idx, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, INDEX)
        print("已写回", INDEX)
    else:
        print("没有可补的，未写入")


if __name__ == "__main__":
    main()
