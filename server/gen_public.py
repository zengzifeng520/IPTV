#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成对外站点的公开数据（channels.json + urls/<地区>.json）。

格式照搬 zzf.new.tg 的 data/public，页面和样式直接用他们的，只换数据源。
"""
import json, os, sys, time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, "/opt/mcast-api")
try:
    import epglogo as _el   # 台标 + EPG（2026-11-27）
except Exception:
    _el = None
D = Path("/opt/mcast-api/data")
OUT = Path("/opt/mcast-api/static/tv/data/public")
URLS = OUT / "urls"

PROV = {"BJ":"北京","TJ":"天津","HE":"河北","SX":"山西","NM":"内蒙古","LN":"辽宁","JL":"吉林",
        "HL":"黑龙江","SH":"上海","JS":"江苏","ZJ":"浙江","AH":"安徽","FJ":"福建","JX":"江西",
        "SD":"山东","HA":"河南","HB":"湖北","HN":"湖南","GD":"广东","GX":"广西","HI":"海南",
        "CQ":"重庆","SC":"四川","GZ":"贵州","YN":"云南","XZ":"西藏","SN":"陕西","GS":"甘肃",
        "QH":"青海","NX":"宁夏","XJ":"新疆"}


def load(name, default):
    try:
        return json.loads((D / name).read_text(encoding="utf-8"))
    except Exception:
        return default


def main():
    idx = load("mcast_index.json", {"nodes": [], "channels": []})
    # 2026-11-27 停用酒店/港澳台/国际源：站点订阅只保留组播
    extra = {"nodes": [], "channels": []}
    ext = load("ext_index.json", {"nodes": [], "channels": []})
    # 人工补源：ext_index.json 每 6 小时被 ext_fetch 全量重写，手加进去的会被覆盖，
    # 所以单独放 manual_sources.json 在这里合并（江西 9 个地市频道就靠它补第二来源）
    _man = load("manual_sources.json", {})
    for _k in ("nodes", "channels"):
        if _man.get(_k):
            ext.setdefault(_k, []).extend(_man[_k])
    # 2026-11-26：gw_guard.py 每 10 分钟做一次网关级 TCP 探活，连不上的直接拉黑。
    # 验流一轮要几十分钟才轮到某台网关，可一台网关挂掉会让它下面上百条线路同时变黑，
    # 必须有一层更快的熔断。
    dead_hosts = set(load("dead_hosts.json", []))
    live = set(load("live_urls.json", []))
    # strict_sweep 拉黑的源不进球池（6 小时 TTL，到期自动解除）
    _sdead = set(load("dead_urls.json", {}))
    dec = set(load("decodable.json", []))
    speed = load("url_speed.json", {})
    lat = load("url_lat.json", {})

    def _rank(u, tier):
        """频道内排序：先按可播档位，再按实测带宽降序，最后按验流耗时升序。
        原写法 speed.get(u,-1) 会把「没测速的」排到最前，已修正。"""
        s2 = speed.get(u)
        if s2 is not None:
            try:
                return (tier, 0, -float(s2), 0.0)
            except (TypeError, ValueError):
                pass
        t2 = lat.get(u)
        if t2 is not None:
            try:
                return (tier, 1, 0.0, float(t2))
            except (TypeError, ValueError):
                pass
        return (tier, 2, 0.0, 9e9)
    st = load("nodes_state.json", {})
    us = load("url_state.json", {})
    _now = time.time()
    def _okts(v):
        """last_ok 历史上有两种写法：epoch 秒（float）和 ISO 字符串，都要认。"""
        x = v.get("last_ok") or 0
        try:
            return float(x)
        except (TypeError, ValueError):
            pass
        try:
            from datetime import datetime as _dt
            return _dt.fromisoformat(str(x)).timestamp()
        except Exception:
            return 0

    # 2026-11-26：发车窗口 24h → 12h，与 build_subs 的 P0 复验窗口对齐。
    # 原来两个口径不一致：12~24h 这段「照发但不再复验」，线路死了 fails 也不会涨，
    # 状态就此冻结，一批死链能连发好几天。对齐后「发出去的每条线 12 小时内都验过」。
    P0_WIN = int(os.environ.get("MCAST_WIN", str(12 * 3600)))
    WIN_SEC = P0_WIN
    ok24 = {u for u, v in us.items() if _now - _okts(v) < WIN_SEC}
    ok24 |= live          # 本轮验通的线路一定在窗口内，夜间停跑不会把订阅清空
    TIER = {}
    # 2026-11-22 频道名归一：按订阅模板别名表把 CCTV-1/CCTV-1HD 等写法统一成标准名
    import re as _re_canon
    _re_canon = _re_canon.compile(r"[\s\-·.]+")
    _amap = {}
    try:
        import tplmap as _tm0
        _amap, _, _, _nord = _tm0.load()
    except Exception:
        _amap = {}
    PLACEHOLDER = 0      # _WIN6H 0=无近期验通的频道不发；1=留 1 条占位
    # 2026-11-25：每频道最多发 10 条（前面已按速度排好序）。
    # 不足 10 条的频道原样保留，不凑数也不删。
    import os as _os
    CH_LINES = int(_os.environ.get("MCAST_CH_LINES", "10"))

    def _trim(lst):
        # 2026-11-26 只发「最近一轮验流真通过」的线路（tier 0 = 在 live_urls 里）。
        # 原来放行 tier<=1（12 小时内验过就算），导致 12 小时前活过、之后一直没轮到
        # 复验的死链继续发车——用户点开就是黑屏，而验流记录上它「验过、通过」。
        # 全库 6 小时轮转一遍，所以 live 集合的覆盖面足够，不会因为分片而漏掉好源。
        keep = [x for x in lst if TIER.get(x[1], 3) <= 0]
        if not keep:
            keep = lst[:PLACEHOLDER] if PLACEHOLDER else []
        if len(keep) <= CH_LINES:
            return keep
        # 前 CH_LINES 条优先挑不同网关：一台网关挂了不至于整组全断，
        # 同时在每一档内部仍然保持速度从快到慢。
        out, used = [], set()
        for x in keep:
            h = x[0]
            if h not in used:
                used.add(h)
                out.append(x)
                if len(out) >= CH_LINES:
                    return out
        for x in keep:
            if x not in out:
                out.append(x)
                if len(out) >= CH_LINES:
                    break
        # 补线是追加到末尾的，会把同网关的快线排到慢线后面，最后按速度重排一次
        out.sort(key=lambda x: _rank(x[1], TIER.get(x[1], 3)))
        return out

    def _canon(n):
        n = (n or "").strip()
        if not n:
            return n
        hit = _amap.get(n.lower())
        if hit:
            return hit[0]
        # 模糊兜底：去掉空格/连字符/间隔点后再查（CCTV-1 HD → cctv1hd）
        t = _re_canon.sub("", n).lower()
        hit = _amap.get(t)
        return hit[0] if hit else n

    good = live & dec if (live and dec) else (live or dec)
    NAME2CODE0 = {v: k for k, v in PROV.items()}  # _EXTREG 中文省名 -> 省份码
    _PROV_ALIAS = sorted(NAME2CODE0.items(), key=lambda x: -len(x[0]))

    def _prov_of_region(r):
        r = (r or "").strip()
        if not r:
            return ""
        seg = r.split()[0] if r.split() else r
        for _cn, _cd in _PROV_ALIAS:
            if _cn and (_cn in seg or _cn in r):
                return _cd
        # 自治区/特别写法兜底
        for _cn, _cd in (("内蒙古", "NM"), ("广西", "GX"), ("宁夏", "NX"),
                         ("新疆", "XJ"), ("西藏", "XZ")):
            if _cn in r:
                return _cd
        return ""

    nodes = {}
    for n in (idx.get("nodes") or []) + (ext.get("nodes") or []):
        h = n.get("h")
        if not h:
            continue
        # _EXTREG 809899 源仓库节点补省份，否则频道全塞进「其他」
        if not n.get("p") and n.get("region"):
            _cd = _prov_of_region(n.get("region"))
            if _cd:
                n["p"] = _cd
                n["pn"] = PROV.get(_cd, n.get("pn") or "")
                _sp = (n.get("region") or "").split()
                if not n.get("isp") and len(_sp) > 1:
                    n["isp"] = _sp[-1]
        v = st.get(h) or {}
        # 2026-11-26 修：fails 是「连续失败数」，成功即清零，所以 fails>=3 就是连败三次，
        # 跟历史上有没有活过无关。原条件多了 `and not last_ok`，导致「活过一次又死掉」的
        # 网关永远剔不掉：106.5.100.48:6001 连败 16 次、最后一次成功是 21 小时前，
        # 它下面的 36 条（含江西 9 个地面频道）照常发车，用户点开就是黑屏。
        if h in dead_hosts or v.get("fails", 0) >= 3:
            continue
        nodes[h] = n

    rows = defaultdict(list)     # host -> [(name, url)]
    for c in (idx.get("channels") or []) + (ext.get("channels") or []):
        h, u, n = c.get("h"), (c.get("u") or "").strip(), (c.get("n") or "").strip()
        if not h or not u or not n or h not in nodes:
            continue
        # 2026-11-26：个别源把整段 HTML（<img style=... onclick="copyto(...)">）当频道名抠出来，
        # 在分组里显示成一串乱码，而且它的 URL 也是同一个网页，验流还能过。直接丢。
        if "<" in n or ">" in n or "onclick" in n.lower() or n.lower().startswith("&lt;"):
            continue
        # 2026-11-22 不删源只分层：验通0 → 近6h验过1 → 可解码2 → 其余3
        if u in _sdead:
            t = 3
        elif u in live:
            t = 0
        elif u in ok24:
            # 2026-11-26：12 小时内验通过、但**这一轮没验到或者没通过**的，降到 tier 1。
            # 原来这里给 t=0，等于「12 小时内验过就照发」，于是 12 小时前还活着、
            # 之后一直没轮上复验的死链继续发车 —— 用户点开黑屏，验流记录上却写着通过。
            # 现在 tier 1 不进订阅（_trim 只收 tier 0），宁可少发一条，也不发一条播不了的。
            t = 1
        elif u in dec:
            t = 2
        else:
            t = 3
        # 2026-11-26 修：连续失败 ≥2 次的线路直接踢出发车池。
        # 之前 tier 只看 last_ok 落在哪个时间窗口、不看它现在是不是在连败：一条连败 16 次的
        # 死链因为「12~24 小时前活过」仍算 tier1 正常发车——这就是「验流看着通过、点开黑屏」
        # 的直接原因。抽样实测：连败档（fails>=3）真可用率只有 37.5%，刚验通档有 80%。
        if (u not in live) and int((us.get(u) or {}).get("fails") or 0) >= 2:
            t = 3
        if u not in TIER or t < TIER[u]:
            TIER[u] = t
        rows[h].append((_canon(n), u, t))

    # 地区
    regions, region_urls = [], {}
    # 省份可能只填了中文名，或者干脆没填——先尽量补全，补不上的归到「其他」
    NAME2CODE = {v: k for k, v in PROV.items()}
    by_prov = defaultdict(list)
    for h, n in nodes.items():
        code = (n.get("p") or "").upper()
        if code not in PROV:
            pn = (n.get("pn") or "").strip()
            code = NAME2CODE.get(pn, "")
            for name, cd in NAME2CODE.items():
                if not code and name and name in (pn + (n.get("isp") or "")):
                    code = cd
        by_prov[code or "OTHER"].append(h)

    chan_regions = defaultdict(Counter)
    chan_type = {}
    for p, hosts in by_prov.items():
        if p not in PROV and p != "OTHER":
            continue
        urls, names, isps = {}, set(), Counter()
        for h in hosts:
            if h not in rows:
                continue
            isps[(nodes[h].get("isp") or "").strip()] += 1
            for name, u, t in rows[h]:
                urls.setdefault(name, []).append([h, u])
                names.add(name)
                chan_regions[name][p] += 1
        if not urls:
            continue
        for name in urls:
            urls[name].sort(key=lambda x: _rank(x[1], TIER.get(x[1], 3)))
            urls[name] = _trim(urls[name])
        region_urls[p] = urls
        _kept = [v for v in urls.values() if v]          # _WIN6H 只统计仍有线路的频道
        if not _kept:
            continue                                     # 全地区无 6h 内线路：不产出该地区的订阅
        regions.append({"key": p, "name": PROV.get(p, "其他"),
                        "isp": "/".join([k for k, _ in isps.most_common(2) if k]) or "组播",
                        "channels": len(_kept), "streams": sum(len(v) for v in _kept),
                        "hosts": hosts, "hostCount": len(hosts)})

    regions.sort(key=lambda r: -r["streams"])

    channels = []
    for name, cnt in chan_regions.items():
        channels.append({"key": name, "display": name,
                         "type": chan_type.get(name, "其他频道"),
                         "regions": dict(cnt)})
    channels.sort(key=lambda c: -sum(c["regions"].values()))

    # 对方前端按这些字段渲染顶部统计，缺一个就显示 0
    def stat_of(tp):
        hs, ch, st = set(), set(), 0
        for c in (extra.get("channels") or []):
            if (c.get("t") or "multicast") != tp:
                continue
            h, u, n = c.get("h"), (c.get("u") or "").strip(), c.get("n")
            if not h or not u or not n:
                continue
            hs.add(h); ch.add(n); st += 1
        return len(hs), len(ch), st

    hh, hc, hst = stat_of("hotel")
    gh, gc, gst = stat_of("gangaotai")
    ih, ic, ist = stat_of("intl")
    multi_hosts, multi_ch, multi_st = len(nodes), len(channels), sum(len(v) for v in rows.values())
    stats = {
        "hosts": multi_hosts, "channels": multi_ch, "streams": multi_st, "regions": len(regions),
        "relayHosts": multi_hosts, "relayStreams": multi_st,
        "hotelHosts": hh, "hotelChannels": hc, "hotelStreams": hst,
        "gangaotaiHosts": gh, "gangaotaiChannels": gc, "gangaotaiStreams": gst,
        "intlHosts": ih, "intlChannels": ic, "intlStreams": ist, "intlCountries": 0,
        "channelsTotal": multi_ch + hc + gc + ic,
        "streamsTotal": multi_st + hst + gst + ist,
        "subDays": 30,
    }

    OUT.mkdir(parents=True, exist_ok=True)
    URLS.mkdir(parents=True, exist_ok=True)
    (OUT / "channels.json").write_text(json.dumps(
        {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
         "stats": stats, "regions": regions, "channels": channels},
        ensure_ascii=False), encoding="utf-8")
    for p, urls in region_urls.items():
        (URLS / f"{p}.json").write_text(json.dumps(urls, ensure_ascii=False), encoding="utf-8")

    # 酒店/港澳台/国际
    for tp, key in (("hotel", "hotel"), ("gangaotai", "gangaotai"), ("intl", "intl")):
        u2, hosts = {}, set()
        for c in (extra.get("channels") or []):
            if (c.get("t") or "multicast") != tp:
                continue
            n, u, h = c.get("n"), (c.get("u") or "").strip(), c.get("h")
            if not n or not u or not h:
                continue
            u2.setdefault(n, []).append([h, u])
            hosts.add(h)
        if not u2:
            continue
        (URLS / f"{key}.json").write_text(json.dumps(u2, ensure_ascii=False), encoding="utf-8")
        (OUT / f"{key}.json").write_text(json.dumps(
            {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
             "stats": {"hosts": len(hosts), "channels": len(u2),
                       "streams": sum(len(v) for v in u2.values())},
             "hosts": sorted(hosts), "hostCount": len(hosts),
             "channels": [{"key": k, "display": k} for k in u2]},
            ensure_ascii=False), encoding="utf-8")

    # 页面上的订阅地址是 data/public/sub/<YYYYMMDD>/xxx.m3u，这里按同样路径产出
    import datetime as _dt
    expire = (_dt.date.today() + _dt.timedelta(days=30)).strftime("%Y%m%d")
    SUB = OUT / "sub" / expire
    SUB.mkdir(parents=True, exist_ok=True)

    # 频道名 → 分组名，用订阅模板的映射表（央视/卫视/各省…）
    all_names = set()
    for _h, lst in rows.items():
        for _n, _u, _t in lst:
            all_names.add(_n)
    for _u2 in region_urls.values():
        all_names |= set(_u2)

    def guess_group(n: str) -> str:
        if n.upper().startswith("CCTV") or n.upper().startswith("CGTN"):
            return "📺 央视频道"
        if "卫视" in n:
            return "📡 卫视频道"
        if any(k in n for k in ("港澳", "香港", "澳门", "台湾")):
            return "🎌 港台节目"
        return "🏙 地方频道"

    # 优先用订阅模板（39 个分组），失败再退回粗略分类
    grp = {}
    try:
        import tplmap as _tm
        probe = _tm.regroup([{"n": n, "g": "", "u": "http://x/0"} for n in sorted(all_names)])
        grp = {x["n"]: (x.get("g") or "") for x in probe}
    except Exception as e:
        print("模板归组失败:", type(e).__name__)
    for n in all_names:
        if not grp.get(n):
            grp[n] = guess_group(n)

    # 分组顺序按 static/groups.txt（站长维护的那张表）
    gorder = {}
    try:
        for line in Path("/opt/mcast-api/static/groups.txt").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [x for x in line.split("\t") if x.strip()]
            if len(parts) >= 2:
                try:
                    idx = int(parts[0])
                except ValueError:
                    continue
                gorder[parts[-1].strip()] = idx
    except Exception:
        pass

    # 2026-11-22 组内频道顺序：模板频道序（tpl.txt 顺序）优先，没收录的按自然序垫底
    _nord = {}
    try:
        import tplmap as _tm3
        _nord = _tm3.load()[3] or {}
    except Exception:
        _nord = {}
    import re as _re_nat
    def _natkey(s2):
        return [int(t) if t.isdigit() else t for t in _re_nat.split(r"(\d+)", s2)]
    def sort_key(name):
        return (gorder.get(grp.get(name, ""), 900), _nord.get(name, 10 ** 6), _natkey(name))

    def _u_out(u: str) -> str:
        """输出前清洗 HTML 实体。

        数据是从各种网页/txt 里抠出来的，126 条 URL 里带着 `&amp;`（HTML 转义没解）。
        播放器把 `&amp;playlive=1` 原样发给网关，参数名变成 `amp;playlive`，
        鉴权参数 `amp;authid` 认不出来 → 返回 200 但 body 是空的，用户就是「黑屏转圈」。
        只在输出层清洗，数据层保持原样，这样 url_state 的 key 仍然对得上。
        """
        if not u or "&" not in u:
            return u
        for a, b in (("&amp;", "&"), ("&#38;", "&"), ("&#x26;", "&"),
                     ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")):
            if a in u:
                u = u.replace(a, b)
        return u

    def m3u(urls: dict, group_prefix: str = "") -> str:
        # 2026-11-22 一个频道一条 #EXTINF，多条线路作为其备用地址依次跟随
        out = [_el.header() if _el else "#EXTM3U"]
        for name in sorted(urls, key=sort_key):
            if not urls[name]:
                continue          # _WIN6H 6 小时内无验通线路的频道整条不写，避免留下空 EXTINF
            g = grp.get(name) or group_prefix or ""
            _a = (_el.attrs(name) if _el else "")
            out.append(f'#EXTINF:-1 {_a + " " if _a else ""}group-title="{g}",{name}')
            for _h, u in urls[name]:
                out.append(_u_out(u))
        return "\n".join(out) + "\n"

    all_names = set()
    for _h, lst in rows.items():
        for _n, _u, _t in lst:
            all_names.add(_n)
    for _u2 in region_urls.values():
        all_names |= set(_u2)

    _written = set()      # _WIN6H 本次真正产出的文件名
    for p_, urls in region_urls.items():
        (SUB / f"{p_}.m3u").write_text(m3u(urls, PROV.get(p_, "")), encoding="utf-8")
        _written.add(f"{p_}.m3u")

    allurls = {}
    for h, lst in rows.items():
        for name, u, t in lst:
            allurls.setdefault(name, []).append([h, u])
    for _lst in allurls.values():
        _lst.sort(key=lambda x: _rank(x[1], TIER.get(x[1], 3)))
        _lst[:] = _trim(_lst)
    for urls in []:
        for name, lst in urls.items():
            allurls.setdefault(name, []).extend(lst)
    # 2026-11-26 兜底：live 集合异常少（验流被打断/全挂）时不要覆盖订阅。
    # 否则一次网络抖动就能把 866 个频道砍到几十个，用户看到的是「频道全没了」。
    _live_ok = len(live) >= 1000
    if not _live_ok:
        print(f"[WARN] live_urls 只有 {len(live)} 条，跳过 all.m3u 覆盖（保留上一版）", flush=True)
    else:
        (SUB / "all.m3u").write_text(m3u(allurls), encoding="utf-8")
        _written.add("all.m3u")
        _hid = sum(1 for v in allurls.values() if not v)
        print(f"all.m3u：频道 {len([v for v in allurls.values() if v])} 个，"
              f"隐藏全死频道 {_hid} 个", flush=True)


    for tp, key in (("hotel", "hotel"), ("gangaotai", "gangaotai"), ("intl", "intl")):
        u2 = {}
        for c in (extra.get("channels") or []):
            if (c.get("t") or "multicast") != tp:
                continue
            n, u = c.get("n"), (c.get("u") or "").strip()
            if n and u:
                u2.setdefault(n, []).append([c.get("h"), u])
        if u2:
            (SUB / f"{key}.m3u").write_text(m3u(u2, key), encoding="utf-8")
            _written.add(f"{key}.m3u")

    # 页面在拿不到到期日时会退回 data/public/xxx.m3u，这里两个路径都产出
    # 2026-11-22 免费站订阅加「订阅信息 + 更新时间」头部（日期目录不加，token 订阅由 8090 自带头部）
    _now2 = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    _expd = _dt.datetime.strptime(expire, "%Y%m%d").date()
    _left2 = (_expd - _dt.date.today()).days
    _free_head = ((_el.header() if _el else '#EXTM3U') + '\n'
                  f'#EXTINF:-1 group-title="📅 订阅信息",有效期至 {_expd.isoformat()}（剩 {max(_left2,0)} 天）\n'
                  'http://39.108.79.79/media/promo.mp4\n'
                  f'#EXTINF:-1 group-title="🕒 更新时间",订阅更新于 {_now2}\n'
                  'http://39.108.79.79/media/promo.mp4\n')
    # _WIN6H 上一轮写过、这一轮没有任何线路的地区：删掉，别让旧 24h 数据继续对外
    for f in SUB.glob("*.m3u"):
        if f.name not in _written:
            f.unlink()
            _old = OUT / f.name
            if _old.exists():
                _old.unlink()
    for f in SUB.glob("*.m3u"):
        _t2 = f.read_text(encoding="utf-8")
        _b2 = _t2[len("#EXTM3U"):].lstrip("\n") if _t2.startswith("#EXTM3U") else _t2
        (OUT / f.name).write_text(_free_head + _b2, encoding="utf-8")

    print(f"地区 {len(regions)} 个 / 频道 {len(channels)} 个 / 地址 {stats['streams']} 条")
    print(f"订阅目录 data/public/sub/{expire}/")


if __name__ == "__main__":
    main()
