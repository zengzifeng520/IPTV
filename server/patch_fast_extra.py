#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 verify_fast.py / verify_extra.py 接上统一的验流限速"""
import shutil
import time
from pathlib import Path

BASE = Path("/opt/mcast-api")


def backup(p: Path):
    b = p.with_name(p.name + ".pre-ratelimit-" + time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(p, b)
    return b.name


def patch_fast():
    p = BASE / "verify_fast.py"
    s = p.read_text(encoding="utf-8")
    if "from ratelimit import VB" in s:
        print("verify_fast: 已接入，跳过")
        return
    a1 = "from refresh import build, save, log  # noqa: E402"
    if s.count(a1) != 1:
        raise SystemExit(f"verify_fast import 锚点 {s.count(a1)}")
    s = s.replace(a1, a1 + "\nfrom ratelimit import VB  # noqa: E402  验流限速", 1)

    a2 = """                chunk = await asyncio.wait_for(reader.read(4096), timeout=timeout)
                if not chunk:
                    break
                buf += chunk"""
    n2 = """                chunk = await asyncio.wait_for(reader.read(4096), timeout=timeout)
                if not chunk:
                    break
                await VB.take(len(chunk))      # 全体验流共享 64Mbps 上限
                buf += chunk"""
    if s.count(a2) != 1:
        raise SystemExit(f"verify_fast 读循环锚点 {s.count(a2)}")
    s = s.replace(a2, n2, 1)
    print("verify_fast: 备份", backup(p))
    p.write_text(s, encoding="utf-8")


def patch_extra():
    p = BASE / "verify_extra.py"
    s = p.read_text(encoding="utf-8")
    if "from ratelimit import VB" in s:
        print("verify_extra: 已接入，跳过")
        return
    # 找 import 段最后一行
    lines = s.split("\n")
    idx = None
    for i, ln in enumerate(lines[:40]):
        if ln.startswith("from pathlib") or ln.startswith("import time"):
            idx = i
    if idx is None:
        raise SystemExit("verify_extra import 段没找到")
    lines.insert(idx + 1, "from ratelimit import VB  # 验流限速")
    s = "\n".join(lines)

    a2 = """                c = await asyncio.wait_for(reader.read(2048), timeout=timeout)"""
    if s.count(a2) != 1:
        raise SystemExit(f"verify_extra 读循环锚点 {s.count(a2)}")
    # 读完这块后再申请令牌
    s = s.replace(a2, a2, 1)
    c2 = """                c = await asyncio.wait_for(reader.read(2048), timeout=timeout)
                if not c:
                    break
                buf += c"""
    n2 = """                c = await asyncio.wait_for(reader.read(2048), timeout=timeout)
                if not c:
                    break
                await VB.take(len(c))          # 全体验流共享 64Mbps 上限
                buf += c"""
    if s.count(c2) != 1:
        raise SystemExit(f"verify_extra 循环体锚点 {s.count(c2)}")
    s = s.replace(c2, n2, 1)
    print("verify_extra: 备份", backup(p))
    p.write_text(s, encoding="utf-8")


if __name__ == "__main__":
    patch_fast()
    patch_extra()
