import json, time, requests
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
sys.path.insert(0,"/opt/mcast-api")
from quake_harvest import pick_account, spend_page, status_ok, fetch_channels

idx=json.loads(Path("/opt/mcast-api/data/mcast_index.json").read_text())
have={n["h"] for n in idx.get("nodes") or []}
acc_id, tok = pick_account()
print("用账号", acc_id, flush=True)
Q='app:"udpxy" AND country_cn:"中国"'

for off in (3000, 12000):
    r=requests.post("https://quake.360.net/api/v3/search/quake_service",timeout=40,
      headers={"X-QuakeToken":tok,"Content-Type":"application/json"},
      json={"query":Q,"start":off,"size":100,"ignore_cache":True,"include":["ip","port"]})
    d=r.json(); spend_page(acc_id)
    hs=[f"{x['ip']}:{x['port']}" for x in d.get("data") or [] if x.get("ip")]
    new=[h for h in hs if h not in have]
    print(f"offset {off}: 返回 {len(hs)} 台，其中新 {len(new)} 台", flush=True)
    if not new: continue
    with ThreadPoolExecutor(30) as ex:
        ok=[h for h,o in zip(new, ex.map(status_ok,new)) if o]
    print(f"  新机器 /status 通过 {len(ok)}/{len(new)}", flush=True)
    got=0
    for h in ok[:3]:
        ch=fetch_channels(h)
        if ch:
            got+=1; print(f"    + {h} {len(ch)} 频道", flush=True)
        time.sleep(1.2)
    print(f"  抽 3 台解析：{got} 台有频道", flush=True)
    time.sleep(8)
