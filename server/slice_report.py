#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""切片效果日报：谁产得多、谁白跑、下一步该往哪挖。

输出两份：终端日志 + /opt/mcast-api/static/slice_report.txt（手机上可直接看）
"""
import json, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATS = Path("/opt/mcast-api/data/slice_stats.json")
OUT = Path("/opt/mcast-api/static/slice_report.txt")
IDX = Path("/opt/mcast-api/data/mcast_index.json")
BJT = timezone(timedelta(hours=8))


def fmt_ago(ts):
    if not ts:
        return "未跑"
    h = (time.time() - ts) / 3600
    return f"{h:.0f}h 前" if h < 48 else f"{h/24:.0f}天前"


def main():
    stats = {}
    if STATS.exists():
        try:
            stats = json.loads(STATS.read_text(encoding="utf-8"))
        except Exception:
            stats = {}
    try:
        idx = json.loads(IDX.read_text(encoding="utf-8"))
        nodes = idx.get("stats", {}).get("nodes", 0)
        streams = idx.get("stats", {}).get("streams", 0)
    except Exception:
        nodes = streams = 0

    rows = []
    for k, v in stats.items():
        tried = v.get("parsed", 0)
        ok = v.get("success", 0)
        rate = (ok / tried * 100) if tried else 0
        rows.append((k, v.get("runs", 0), tried, ok, rate, v.get("last", 0)))

    rows.sort(key=lambda x: (-x[4], -x[3]))
    good = [r for r in rows if r[2] >= 3 and r[4] >= 5]
    bad = [r for r in rows if r[2] >= 3 and r[4] == 0]
    never = [r for r in rows if r[1] == 0]

    lines = []
    lines.append(f"切片采集日报  {datetime.now(BJT):%Y-%m-%d %H:%M}")
    lines.append(f"索引：{nodes} 台 / {streams} 条地址")
    lines.append("")
    lines.append(f"{'切片':16}{'轮次':>4}{'解析':>6}{'成功':>6}{'成功率':>8}   最近")
    for k, runs, tried, ok, rate, last in rows[:15]:
        lines.append(f"{k:16}{runs:>4}{tried:>6}{ok:>6}{rate:>7.0f}%   {fmt_ago(last)}")
    if not rows:
        lines.append("（还没有数据，等第一轮跑完）")
    lines.append("")
    if good:
        lines.append("值得重点跑：" + "、".join(f"{r[0]}({r[4]:.0f}%)" for r in good[:5]))
    if bad:
        lines.append("连续零产出，建议剔除：" + "、".join(r[0] for r in bad[:8]))
    if never:
        lines.append(f"尚未跑过：{len(never)} 个切片")

    text = "\n".join(lines) + "\n"
    print(text)
    try:
        OUT.write_text(text, encoding="utf-8")
    except Exception:
        pass


if __name__ == "__main__":
    main()
