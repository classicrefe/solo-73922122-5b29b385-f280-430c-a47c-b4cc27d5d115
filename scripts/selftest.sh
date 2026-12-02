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
export DOME_DB_PATH="$ROOT/data/selftest.db"
export DOME_ENABLE_RESET=true
export DOME_SEED_DEMO=false
export DOME_RECOMPUTE_DELAY_SECONDS="${DOME_RECOMPUTE_DELAY_SECONDS:-1}"
rm -f "$DOME_DB_PATH" "$DOME_DB_PATH"-wal "$DOME_DB_PATH"-shm

echo "==================== 1/4 求解器单元测试 ===================="
"$PY" -m unittest tests.test_solver -v

echo "==================== 2/4 API 流程测试 (pytest) ===================="
"$PY" -m pytest tests/test_api_flow.py -v

echo "==================== 3/4 启动真实 uvicorn (port $PORT) ===================="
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

echo "==================== 4/4 HTTP 脚本：演示 / E2E / 并发 ===================="
"$PY" scripts/demo_reject_correction.py --base-url "http://127.0.0.1:$PORT"
"$PY" scripts/e2e_checks.py --base-url "http://127.0.0.1:$PORT" --recompute-delay "$DOME_RECOMPUTE_DELAY_SECONDS"
"$PY" scripts/concurrency_check.py --base-url "http://127.0.0.1:$PORT"

echo
echo "ALL_SELFTESTS_PASSED"
