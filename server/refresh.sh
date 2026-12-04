#!/bin/bash
# 从远端拉最新索引，校验后原子替换；URL 写在 index_url 里，为空则跳过
set -e
URL=$(head -1 /opt/mcast-api/index_url 2>/dev/null | tr -d '\r\n' || true)
[ -z "$URL" ] && exit 0
tmp=$(mktemp)
curl -fsSL --max-time 120 "$URL" -o "$tmp" || { rm -f "$tmp"; exit 1; }
python3 - "$tmp" <<'PY'
import json,sys
d=json.load(open(sys.argv[1],encoding='utf-8'))
assert d.get('channels') and d.get('stats',{}).get('nodes'), '索引内容不合理'
print('ok', d['stats'])
PY
mv "$tmp" /opt/mcast-api/data/mcast_index.json
echo "$(date -Is) 索引已更新"
