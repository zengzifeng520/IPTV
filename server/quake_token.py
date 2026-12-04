#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Quake 账号管理：查看 / 切换 / 标记耗尽。

  python3 quake_token.py            # 列表
  python3 quake_token.py --use 1    # 切到第 2 个账号（从 0 开始）
  python3 quake_token.py --add 账号ID token 备注
"""
import argparse, json
from pathlib import Path

P = Path("/opt/mcast-api/data/quake_accounts.json")


def load():
    return json.loads(P.read_text(encoding="utf-8"))


def save(d):
    P.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--use", type=int)
    ap.add_argument("--add", nargs=3, metavar=("ID", "TOKEN", "NOTE"))
    ap.add_argument("--reset", type=int, help="把某个账号的耗尽标记清除")
    ap.add_argument("--verify", type=int, help="实名认证通过后，标记该账号为可用")
    a = ap.parse_args()
    d = load()

    if a.add:
        d["accounts"].append({"id": a.add[0], "name": a.add[2], "token": a.add[1],
                              "exhausted": False, "added": ""})
        save(d); print("已添加")
    if a.reset is not None:
        d["accounts"][a.reset]["exhausted"] = False
        d["accounts"][a.reset].pop("note", None)
        save(d); print("已恢复")
    if a.verify is not None:
        acc = d["accounts"][a.verify]
        acc["status"] = "active"
        acc["exhausted"] = False
        acc.pop("note", None)
        save(d); print(f"已标记 {acc['id']} 为可用")
    if a.use is not None:
        d["active"] = a.use
        save(d); print(f"已切换到 {d['accounts'][a.use]['id']}")

    d = load()
    print(f"{'':2}{'账号':18}{'备注':10}{'积分':>6}  状态")
    for i, x in enumerate(d["accounts"]):
        flag = "→" if i == d.get("active") else " "
        state = ("待实名" if x.get("status") == "pending_verify"
                 else "已耗尽" if x.get("exhausted") else "可用")
        print(f"{flag} {x['id']:<18}{x.get('name',''):10}{x.get('credits',0):>6}  {state}")


if __name__ == "__main__":
    main()
