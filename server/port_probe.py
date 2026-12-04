import json, time, requests
from pathlib import Path
TOK = Path("/opt/mcast-api/.quake_token").read_text().strip()
PARSED = set()
p = Path("/opt/mcast-api/data/cq_parsed.json")
if p.exists():
    d = json.loads(p.read_text())
    PARSED = set(d if isinstance(d, list) else d.keys())
print("已解析", len(PARSED), flush=True)

def q(query, size=100):
    r = requests.post("https://quake.360.net/api/v3/search/quake_service", timeout=40,
        headers={"X-QuakeToken": TOK, "Content-Type": "application/json"},
        json={"query": query, "start": 0, "size": size, "ignore_cache": True,
              "include": ["ip", "port"]})
    d = r.json()
    tot = (d.get("meta") or {}).get("pagination", {}).get("total")
    return tot, [f"{x['ip']}:{x['port']}" for x in d.get("data") or []]

for port in ["4022", "8080", "9981", "9000", "8500", "8888", "4000", "5140", "6001", "8000"]:
    try:
        tot, hs = q(f'app:"udpxy" AND port:"{port}"')
        new = [h for h in hs if h not in PARSED]
        print(f"port {port:5} 总数 {tot}  样本 {len(hs)}  其中新 {len(new)}", flush=True)
    except Exception as e:
        print(f"port {port:5} ERR {type(e).__name__}", flush=True)
    time.sleep(10)
