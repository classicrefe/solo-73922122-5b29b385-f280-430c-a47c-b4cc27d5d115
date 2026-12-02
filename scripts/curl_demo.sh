#!/usr/bin/env bash
# 与在 FastAPI /docs（Swagger UI）上逐接口点击等价的 curl 演示：
#   启动：docker compose up -d --build   （已带 DOME_SEED_DEMO=true 种子场景）
#   复现：bash scripts/curl_demo.sh
# 剧情：机号1 当前 50 → 领单固定 44；把环形闭合接缝(3→1)更正为 [15,19]
#       → 与已发 44 档冲突（负环权 -1）→ HTTP 409 退回，原接缝/工单照用。
set -u
BASE="${BASE_URL:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"

section() {
  echo
  echo "======================================================================"
  echo "$*"
  echo "======================================================================"
}

call() {
  local method="$1" path="$2" data="${3:-}" tmp code
  tmp="$(mktemp)"
  if [ -n "$data" ]; then
    code=$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$data")
  else
    code=$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE$path")
  fi
  echo ">>> $method $path"
  echo "HTTP $code"
  "$PY" -m json.tool "$tmp" 2>/dev/null || cat "$tmp"
  rm -f "$tmp"
}

section "0. 健康检查"
call GET /api/health

section "1. 种子全场快照（compose 首次启动自动载入：3 机 + 3 条环形接缝）"
curl -sS "$BASE/api/state" | "$PY" -c "
import json,sys
d=json.load(sys.stdin)
print('projectors:', [(p['machine_no'], p['lo'], p['hi']) for p in d['projectors']])
print('seams      :', [(s['id'], s['ordinal'], str(s['a'])+'->'+str(s['b']), s['dmin'], s['dmax']) for s in d['seams']])
print('orders     :', len(d['orders']))
"

section "2. 领单：机号1 上报当前档 50  →  期望 dispatch_gear=44（可行区间 [0,44]）"
call POST /api/orders/dispatch '{"machine_no":1,"current_level":50}'

section "3. 重领：同一机号再领  →  期望 200 already_issued=true，仍是 WO-0001 / 44"
call POST /api/orders/dispatch '{"machine_no":1,"current_level":999}'

section "4. 提交更正：接缝 #3（机号3→机号1）区间改为 [15,19]  →  期望 409 CORRECTION_REJECTED"
call POST /api/seams/3/corrections '{"dmin":15,"dmax":19,"reason":"curl demo: 与已发44档冲突"}'

section "5. 核对原接缝未被改动（仍为 [-20,20], version=1）"
curl -sS "$BASE/api/seams" | "$PY" -c "
import json,sys
for s in json.load(sys.stdin)['seams']:
    print('seam#%s ordinal=%s %s->%s [%s,%s] version=%s' % (s['id'], s['ordinal'], s['a'], s['b'], s['dmin'], s['dmax'], s['version']))
"

section "6. 核对原工单照用（WO-0001 机号1 固定 44，dispatched）"
curl -sS "$BASE/api/orders" | "$PY" -c "
import json,sys
for o in json.load(sys.stdin)['orders']:
    print('%s machine=%s current=%s gear=%s status=%s' % (o['order_no'], o['machine_no'], o['current_level'], o['dispatch_gear'], o['status']))
"

section "7. 更正单留痕（status=rejected，含负环解释）"
curl -sS "$BASE/api/corrections" | "$PY" -c "
import json,sys
for c in json.load(sys.stdin)['corrections']:
    print('%s target=seam#%s after=[%s,%s] status=%s' % (c['correction_no'], c['target_seam_id'], c['new_dmin'], c['new_dmax'], c['status']))
    if c.get('conflict'):
        print('  cycle_total_weight =', c['conflict']['cycle_total_weight'])
        for e in c['conflict']['cycle']:
            print('   -', e['constraint'], 'weight=', e['weight'])
"

echo
echo "完成。浏览器打开 $BASE/docs 可在 Swagger UI 中手动复现以上每一步。"
