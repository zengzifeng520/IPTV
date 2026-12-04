#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按端口轮转采集：每个小时换一个端口切片。

实测同一条 Quake 账号，换端口过滤条件后命中的是**几乎完全不同的一批机器**：
  8888 → 3,588 台（样本 100 中 94 台没扫过）
  4000 → 2,299 台（89 新）
  4022 → 1,113 台（78 新）
这比在综合查询里翻第 200 页有效得多。
"""
import os, subprocess, sys
from datetime import datetime

PORTS = ["8888", "4000", "4022", "8000", "9000", "6001"]

def main():
    per = os.environ.get("PARSE_LIMIT", "60")
    pages = os.environ.get("PAGES", "2")
    if len(sys.argv) > 1 and sys.argv[1] == "rotate":
        port = PORTS[datetime.now().hour % len(PORTS)]
    elif len(sys.argv) > 1:
        port = sys.argv[1]
    else:
        port = ""
    cmd = [sys.executable, "/opt/mcast-api/quake_harvest.py",
           "--pages", pages, "--parse-limit", per]
    if port:
        cmd += ["--port", port]
    print(f"[rotate] port={port or 'all'}", flush=True)
    subprocess.run(cmd, check=False)

if __name__ == "__main__":
    main()
