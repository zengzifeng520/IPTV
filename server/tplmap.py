#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按模板给频道归组：别名 → 标准名 + 分组。

模板格式（与数数 txt2m3u 一致）：
    央视频道,#genre#
    CCTV1：CCTV1#CCTV1综合#CCTV-1综合
    ...

服务端生成订阅、页面导出 M3U 都走这里，保证分组口径一致。
"""
from __future__ import annotations
import re as _re_gs
_re_gs = _re_gs.compile(r'^[^\u4e00-\u9fff\w]+')

import threading
from pathlib import Path

TPL_PATH = Path("/opt/mcast-api/static/tpl.txt")
GROUPS_PATH = Path("/opt/mcast-api/static/groups.txt")
_lock = threading.Lock()
_cache: dict = {"mtime": 0.0, "map": {}, "order": {}, "names": {}, "norder": {},
                "gmt": 0.0, "glabel": {}, "gorder": {}, "gfallback": {}}

# ---- 全国省市归类（2026-11-22）：模板没收的省市频道按名字归到省分组 ----
PROV_GROUPS = {
    "北京": "北京节目", "天津": "天津节目", "河北": "河北节目", "山西": "山西节目",
    "内蒙古": "内蒙古节目", "辽宁": "辽宁节目", "吉林": "吉林节目", "黑龙江": "黑龙江节目",
    "上海": "上海节目", "江苏": "江苏节目", "浙江": "浙江节目", "安徽": "安徽节目",
    "福建": "福建节目", "江西": "江西节目", "山东": "山东节目", "河南": "河南节目",
    "湖北": "湖北节目", "湖南": "湖南节目", "广东": "广东频道", "广西": "广西节目",
    "海南": "海南节目", "重庆": "重庆节目", "四川": "四川节目", "贵州": "贵州节目",
    "云南": "云南节目", "西藏": "西藏节目", "陕西": "陕西节目", "甘肃": "甘肃节目",
    "青海": "青海节目", "宁夏": "宁夏节目", "新疆": "新疆节目",
    "香港": "港台节目", "澳门": "港台节目", "台湾": "港台节目",
}
# 地级市/州 → 省（频道名前缀命中即归省，覆盖全国主要地级行政区）
CITY_PROV = {}
for _pv, _cities in {
    "河北": "石家庄 保定 唐山 秦皇岛 邯郸 邢台 张家口 承德 沧州 廊坊 衡水",
    "山西": "太原 大同 阳泉 长治 晋城 朔州 晋中 运城 忻州 临汾 吕梁",
    "内蒙古": "呼和浩特 包头 乌海 赤峰 通辽 鄂尔多斯 呼伦贝尔 巴彦淖尔 乌兰察布 兴安盟 锡林郭勒 阿拉善",
    "辽宁": "沈阳 大连 鞍山 抚顺 本溪 丹东 锦州 营口 阜新 辽阳 盘锦 铁岭 朝阳 葫芦岛",
    "吉林": "四平 辽源 通化 白山 松原 白城 延边",
    "黑龙江": "哈尔滨 齐齐哈尔 鸡西 鹤岗 双鸭山 大庆 伊春 佳木斯 七台河 牡丹江 黑河 绥化 大兴安岭",
    "江苏": "南京 无锡 徐州 常州 苏州 南通 连云港 淮安 盐城 扬州 镇江 泰州 宿迁",
    "浙江": "杭州 宁波 温州 嘉兴 湖州 绍兴 金华 衢州 舟山 台州 丽水",
    "安徽": "合肥 芜湖 蚌埠 淮南 马鞍山 淮北 铜陵 安庆 黄山 滁州 阜阳 宿州 六安 亳州 池州 宣城",
    "福建": "福州 厦门 莆田 三明 泉州 漳州 南平 龙岩 宁德",
    "江西": "南昌 景德镇 萍乡 九江 新余 鹰潭 赣州 吉安 抚州 上饶",
    "山东": "济南 青岛 淄博 枣庄 东营 烟台 潍坊 济宁 泰安 威海 日照 临沂 德州 聊城 滨州 菏泽",
    "河南": "郑州 开封 洛阳 平顶山 安阳 鹤壁 新乡 焦作 濮阳 许昌 漯河 三门峡 南阳 商丘 信阳 周口 驻马店 济源",
    "湖北": "武汉 黄石 十堰 宜昌 襄阳 鄂州 荆门 孝感 荆州 黄冈 咸宁 随州 恩施 仙桃 潜江 天门",
    "湖南": "长沙 株洲 湘潭 衡阳 邵阳 岳阳 常德 张家界 益阳 郴州 永州 怀化 娄底 湘西",
    "广东": "广州 韶关 深圳 珠海 汕头 佛山 江门 湛江 茂名 肇庆 惠州 梅州 汕尾 河源 阳江 清远 东莞 中山 潮州 揭阳 云浮",
    "广西": "南宁 柳州 桂林 梧州 北海 防城港 钦州 贵港 玉林 百色 贺州 河池 来宾 崇左",
    "海南": "海口 三亚 三沙 儋州",
    "重庆": "万州 涪陵 黔江",
    "四川": "成都 自贡 攀枝花 泸州 德阳 绵阳 广元 遂宁 内江 乐山 南充 眉山 宜宾 广安 达州 雅安 巴中 资阳 阿坝 甘孜 凉山",
    "贵州": "贵阳 六盘水 遵义 安顺 毕节 铜仁 黔东南 黔南 黔西南",
    "云南": "昆明 曲靖 玉溪 保山 昭通 丽江 普洱 临沧 大理 红河 文山 西双版纳 楚雄 德宏 怒江 迪庆",
    "西藏": "拉萨 日喀则 昌都 林芝 山南 那曲 阿里",
    "陕西": "西安 铜川 宝鸡 咸阳 渭南 延安 汉中 榆林 安康 商洛",
    "甘肃": "兰州 嘉峪关 金昌 白银 天水 武威 张掖 平凉 酒泉 庆阳 定西 陇南 临夏 甘南",
    "青海": "西宁 海东 海北 黄南 果洛 玉树 海西",
    "宁夏": "银川 石嘴山 吴忠 固原 中卫",
    "新疆": "乌鲁木齐 克拉玛依 吐鲁番 哈密 昌吉 博尔塔拉 巴音郭楞 阿克苏 克孜勒苏 喀什 和田 伊犁 塔城 阿勒泰 石河子",
}.items():
    for _city in _cities.split():
        CITY_PROV[_city] = _pv


def _prov_of(name: str, orig_group: str = "") -> str:
    """从频道名或原始分组名猜省份，返回省分组名；猜不到返回空。"""
    _t = (name or "") + " " + (orig_group or "")
    for prov, grp in PROV_GROUPS.items():
        if prov in _t:
            return grp
    for city, prov in CITY_PROV.items():
        if (name or "").startswith(city) or city in (orig_group or ""):
            return PROV_GROUPS[prov]
    return ""


import re as _re0
_re0 = _re0.compile(r"^CCTV[-\s]?\d|^CCTV\d|^CCTV\+", _re0.I)

OTHER = "未分组"


def _parse(text: str):
    alias_map: dict[str, tuple[str, str]] = {}
    order: dict[str, int] = {}
    names: dict[str, str] = {}
    norder: dict[str, int] = {}
    group = OTHER
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.endswith(",#genre#"):
            group = line[: -len(",#genre#")].strip()
            order.setdefault(group, len(order))
            continue
        sep = "：" if "：" in line else (":" if ":" in line else None)
        if not sep:
            continue
        i = line.index(sep)
        std = line[:i].strip()
        if not std:
            continue
        names[std] = group
        norder.setdefault(std, len(norder))
        for a in line[i + 1:].split("#"):
            a = a.strip()
            if a:
                alias_map[a.lower()] = (std, group)
        alias_map.setdefault(std.lower(), (std, group))
    order.setdefault(OTHER, len(order))
    return alias_map, order, names, norder


def load():
    """按 mtime 热加载模板，返回 (别名映射, 分组顺序, 标准名表)。"""
    try:
        mtime = TPL_PATH.stat().st_mtime
    except OSError:
        return {}, {OTHER: 0}, {}, {}
    with _lock:
        if mtime != _cache["mtime"]:
            alias_map, order, names, norder = _parse(TPL_PATH.read_text(encoding="utf-8", errors="ignore"))
            _cache.update({"mtime": mtime, "map": alias_map, "order": order,
                           "names": names, "norder": norder})
        return _cache["map"], _cache["order"], _cache["names"], _cache["norder"]


def load_groups():
    """读取分组显示表：把内部组名映射成带 emoji 的展示名，并决定顺序。

    groups.txt 每行形如「2\t📺 央视频道」，第一列是顺序，第二列是展示名。
    内部组名 = 去掉 emoji 和前导空格后的名字。
    """
    try:
        mtime = GROUPS_PATH.stat().st_mtime
    except OSError:
        return {}, {}, {}
    with _lock:
        if mtime != _cache["gmt"]:
            label, order = {}, {}
            for line in GROUPS_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [x for x in line.split("\t") if x.strip()]
                if len(parts) < 2:
                    continue
                try:
                    idx = int(parts[0].strip())
                except ValueError:
                    idx = len(order) + 1
                shown = parts[-1].strip().replace("\ufe0f", "")
                # 内部名 = 去掉开头所有 emoji/符号（2026-11-22 修：⛰❄ 等 U+26xx 区段
                # 的 emoji 老逻辑没剥掉，导致山西/黑龙江节目组永远匹配不上）
                base = _re_gs.sub("", shown) or shown
                base = base.strip()
                label[base] = shown
                order[base] = idx
            fb = {
                "地方": next((k for k in label if "地方" in k), ""),
                "其他": next((k for k in label if "其他" in k), ""),
                "iptv": next((k for k in label if "IPTV" in k.upper()), ""),
            }
            _cache.update({"gmt": mtime, "glabel": label, "gorder": order, "gfallback": fb})
        return _cache["glabel"], _cache["gorder"], _cache["gfallback"]


def regroup(rows: list[dict]) -> list[dict]:
    """把 {n,g,u,...} 按模板归组：改名、改分组、按模板顺序排、同名去重。

    模板里没有的频道不会丢，统一进「未分组」。
    """
    alias_map, order, _, norder = load()
    if not alias_map:
        return rows

    out, seen = [], set()

    glabel, gorder, fb = load_groups()

    def show(g: str) -> tuple[str, int]:
        if g in glabel:
            return glabel[g], gorder.get(g, 999)
        if "IPTV" in g.upper() and fb["iptv"]:
            return glabel[fb["iptv"]], gorder.get(fb["iptv"], 900)
        if (g.endswith("节目") or g.endswith("频道")) and fb["地方"]:
            return glabel[fb["地方"]], gorder.get(fb["地方"], 901)
        if fb["其他"]:
            return glabel[fb["其他"]], gorder.get(fb["其他"], 902)
        return g, 999

   # 同一频道允许多条线路，只去掉完全重复的
    for r in rows:
        name = (r.get("n") or "").strip()
        hit = alias_map.get(name.lower())
        if hit:
            std, group = hit
        else:
            std, group = name, OTHER
            # CCTV/CGTN 前缀优先归央视（如 CCTV1-HD）；
            # 模板没收的省市频道（如“内蒙古新闻综合”“东营新闻综合”）按名字归省
            if "4K" in name.upper() or "8K" in name.upper():
                group = "4K-节目"   # 2026-11-24：统一归组，站长可按这一个分组整体开关
            elif _re0.match(name) or name.upper().startswith("CGTN"):
                group = "央视频道"
            elif name.upper().startswith("IPTV"):
                group = "IPTV节目"
            else:
                _pg = _prov_of(name, r.get("g") or "")
                if _pg:
                    group = _pg
        key = (group, std, (r.get("u") or "").strip())
        if key in seen:
            continue
        seen.add(key)
        disp, dord = show(group)
        out.append({**r, "n": std, "g": disp, "_ord": dord})

    import re as _re

    def nat(s: str):
        """CCTV1 < CCTV2 < CCTV10，别按字典序排成 CCTV1,CCTV10,CCTV2。"""
        return [int(t) if t.isdigit() else t for t in _re.split(r"(\d+)", s)]

    out.sort(key=lambda x: (x["_ord"], norder.get(x["n"], 10 ** 6), nat(x["n"])))
    for x in out:
        x.pop("_ord", None)
    return out
