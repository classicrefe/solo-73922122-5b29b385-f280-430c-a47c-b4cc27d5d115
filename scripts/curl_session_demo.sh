#!/usr/bin/env bash
# 开场/散场剧情的 curl 演示（与在 FastAPI /docs 上逐接口点击等价）。
# 前置：docker compose up -d --build（DOME_SEED_DEMO=true 已自动载入 3 机环形接缝），
#       或本地以 DOME_ENABLE_RESET=true DOME_SEED_DEMO=true 启动 uvicorn。
# 复现：bash scripts/curl_session_demo.sh
#
# 剧情：
#   种子 3 机环形接缝 → 领单完工 → 开场 SS-0001 → 放映中变更被拒、更正挂起 →
#   旧号不能散场 → 凭当前号散场 → 挂起更正按序自动生效 → 第二场验证场次号递增。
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

section "0. 健康检查 + 重置并重建演示场景（3 机环形接缝，等同 compose 种子）"
call GET /api/health
call POST /api/admin/reset '{"confirm":true}'
call POST /api/projectors/bulk '{"projectors":[{"machine_no":1,"lo":0,"hi":100},{"machine_no":2,"lo":0,"hi":100},{"machine_no":3,"lo":0,"hi":24}]}'
call POST /api/seams/bulk '{"seams":[{"a":1,"b":2,"dmin":-10,"dmax":10},{"a":2,"b":3,"dmin":-10,"dmax":10},{"a":3,"b":1,"dmin":-20,"dmax":20}]}'

section "1. 无完工工单时开场 → 期望 409 OPEN_NO_COMPLETED_ORDER"
call POST /api/sessions/open

section "2. 三机领单并全部完工（44 / 34 / 24）"
call POST /api/orders/dispatch '{"machine_no":1,"current_level":50}'
call POST /api/orders/dispatch '{"machine_no":2,"current_level":100}'
call POST /api/orders/dispatch '{"machine_no":3,"current_level":0}'
call POST /api/orders/complete '{"machine_no":1}'
call POST /api/orders/complete '{"machine_no":2}'
call POST /api/orders/complete '{"machine_no":3}'

section "3. 开场 → 期望 201，发场次号 SS-0001，附开场快照"
call POST /api/sessions/open

section "4. 重复开场 → 期望 409 SESSION_ALREADY_OPEN"
call POST /api/sessions/open

section "5. 放映中退回新增机位/录入接缝/全场重置 → 均 409 SESSION_ACTIVE"
call POST /api/projectors '{"machine_no":9,"lo":0,"hi":10}'
call POST /api/seams '{"a":1,"b":3,"dmin":0,"dmax":5}'
call POST /api/admin/reset '{"confirm":true}'

section "6. 放映中照常受理接缝更正 → 202 入队（job=pending，不生效）"
call POST /api/seams/3/corrections '{"dmin":15,"dmax":20,"reason":"放映中受理，散场后生效"}'

section "7. 稍候核对：更正仍 accepted、接缝仍是 [-20,20] v1（worker 在映期间不认领）"
sleep 1
curl -sS "$BASE/api/corrections" | "$PY" -c "
import json,sys
for c in json.load(sys.stdin)['corrections']:
    print(c['correction_no'], 'target=seam#%s'%c['target_seam_id'], 'status='+c['status'])
"
curl -sS "$BASE/api/seams" | "$PY" -c "
import json,sys
for s in json.load(sys.stdin)['seams']:
    print('seam#%s [%s,%s] version=%s' % (s['id'], s['dmin'], s['dmax'], s['version']))
"

section "8. 旧场次号不能结束新场次（先造一个旧号 SS-0000）→ 期望 409 SESSION_NO_MISMATCH"
call POST /api/sessions/close '{"session_no":"SS-0000"}'

section "9. 凭当前场次号散场 → 200，摘要列出待续办更正"
call POST /api/sessions/close '{"session_no":"SS-0001"}'

section "10. 散场后自动续办：轮询更正至 applied，接缝变 [15,20] v2"
sleep 1
curl -sS "$BASE/api/corrections" | "$PY" -c "
import json,sys
for c in json.load(sys.stdin)['corrections']:
    print(c['correction_no'], 'status='+c['status'], 'applied_at='+str(c['applied_at']))
"
curl -sS "$BASE/api/seams" | "$PY" -c "
import json,sys
for s in json.load(sys.stdin)['seams']:
    print('seam#%s [%s,%s] version=%s' % (s['id'], s['dmin'], s['dmax'], s['version']))
"
call GET /api/sessions

section "11. 再开一场：场次号递增为 SS-0002，随后散场"
call POST /api/sessions/open
call POST /api/sessions/close '{"session_no":"SS-0002"}'

echo
echo "完成。浏览器打开 $BASE/docs 可在 Swagger UI 中手动复现以上每一步。"
