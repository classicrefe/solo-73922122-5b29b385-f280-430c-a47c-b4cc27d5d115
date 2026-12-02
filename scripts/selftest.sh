#!/usr/bin/env bash
# 一键自测：求解器单测 + API 流程测试 + 起真实 uvicorn 跑演示/E2E/并发脚本。
# 用法：bash scripts/selftest.sh
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x /tmp/domevenv/bin/python ]; then PY=/tmp/domevenv/bin/python; else PY=python3; fi
fi
echo "使用 Python: $PY ($($PY --version 2>&1))"

PORT="${PORT:-8123}"
SESSION_PORT="${SESSION_PORT:-8124}"
export DOME_DB_PATH="$ROOT/data/selftest.db"
export DOME_ENABLE_RESET=true
export DOME_SEED_DEMO=false
export DOME_RECOMPUTE_DELAY_SECONDS="${DOME_RECOMPUTE_DELAY_SECONDS:-1}"
rm -f "$DOME_DB_PATH" "$DOME_DB_PATH"-wal "$DOME_DB_PATH"-shm

echo "==================== 1/5 求解器单元测试 ===================="
"$PY" -m unittest tests.test_solver -v

echo "==================== 2/5 API 流程测试 (pytest) ===================="
"$PY" -m pytest tests/ -v

echo "==================== 3/5 启动真实 uvicorn (port $PORT) ===================="
"$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" > /tmp/dome-selftest-uvicorn.log 2>&1 &
UVI_PID=$!
cleanup() {
  kill "$UVI_PID" 2>/dev/null || true
  for _ in $(seq 1 50); do
    kill -0 "$UVI_PID" 2>/dev/null || break
    sleep 0.1
  done
  kill -KILL "$UVI_PID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then break; fi
  sleep 0.25
done
curl -fsS "http://127.0.0.1:$PORT/api/health" && echo

echo "==================== 4/5 HTTP 脚本：演示 / E2E / 并发 ===================="
"$PY" scripts/demo_reject_correction.py --base-url "http://127.0.0.1:$PORT"
"$PY" scripts/e2e_checks.py --base-url "http://127.0.0.1:$PORT" --recompute-delay "$DOME_RECOMPUTE_DELAY_SECONDS"
"$PY" scripts/concurrency_check.py --base-url "http://127.0.0.1:$PORT"

echo "==================== 5/5 开场/散场 E2E（含放映中真实重启，port $SESSION_PORT）===================="
SESSION_DB="$ROOT/data/session-selftest.db"
HOST_CTRL="/tmp/dome-session-host.$$.sock"
rm -f "$SESSION_DB" "$SESSION_DB"-wal "$SESSION_DB"-shm "$HOST_CTRL" "$HOST_CTRL.result"
DOME_DB_PATH="$SESSION_DB" DOME_ENABLE_RESET=true DOME_SEED_DEMO=false \
DOME_RECOMPUTE_DELAY_SECONDS=1 DOME_E2E_HOST_CONTROL="$HOST_CTRL" \
  "$PY" scripts/service_host.py --host 127.0.0.1 --port "$SESSION_PORT" \
  --control "$HOST_CTRL" > /tmp/dome-session-uvicorn.log 2>&1 &
HOST_PID=$!
stop_session() {
  printf 'stop' > "$HOST_CTRL" 2>/dev/null || true
  for _ in $(seq 1 50); do
    kill -0 "$HOST_PID" 2>/dev/null || break
    sleep 0.1
  done
  kill -TERM "$HOST_PID" 2>/dev/null || true
  kill -KILL "$HOST_PID" 2>/dev/null || true
}
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$SESSION_PORT/api/health" >/dev/null 2>&1; then break; fi
  sleep 0.25
done
curl -fsS "http://127.0.0.1:$SESSION_PORT/api/health" && echo
DOME_E2E_HOST_CONTROL="$HOST_CTRL" DOME_DB_PATH="$SESSION_DB" \
  "$PY" scripts/session_e2e.py --base-url "http://127.0.0.1:$SESSION_PORT" \
  --recompute-delay "$DOME_RECOMPUTE_DELAY_SECONDS"
stop_session

echo
echo "ALL_SELFTESTS_PASSED"
