#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 tokens.json 里早期签发的 token 并入 users.json，后台就能统一管理。"""
import json, datetime
from pathlib import Path

D = Path("/opt/mcast-api/data")
TK = D / "tokens.json"
US = D / "users.json"
today = datetime.date.today()
default_exp = (today + datetime.timedelta(days=30)).isoformat()

try:
    tk = json.loads(TK.read_text(encoding="utf-8"))
except Exception:
    tk = {}
try:
    us = json.loads(US.read_text(encoding="utf-8"))
except Exception:
    us = {"users": []}

users = us.get("users") or []
have = {u.get("token") for u in users}
added = 0
for day, rec in (tk or {}).items():
    if not isinstance(rec, dict):
        continue
    for tok, v in rec.items():
        if not tok or tok in have:
            continue
        users.append({
            "name": (v.get("ip") or "旧用户"),
            "token": tok,
            "expire": default_exp,
            "created": str(v.get("created") or day)[:16].replace("T", " "),
            "hits": int(v.get("hits") or 0),
        })
        have.add(tok)
        added += 1

us["users"] = users
us["updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
US.write_text(json.dumps(us, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"并入 {added} 个旧 token，用户表共 {len(users)} 个")
