#!/usr/bin/env python3
"""并发领单 / 并发报完工 自测（针对正在运行的真实 HTTP 服务，非 TestClient）。

覆盖：
1. 同一机号 24 个线程用 Barrier 同时领单 → 恰好一张工单、全部返回同一档位；
2. 32 台投影机、每台 4 次领单请求（共 128 个，16 线程池）→ 每机恰一单一档，
   且所有已发固定档与全部环形接缝共同满足（用 app.solver 独立复核）；
3. 32 个线程屏障并发报完工 + 重复上报 → 全部 completed 且幂等。

用法：
    python3 scripts/concurrency_check.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dome_client import HttpError, get, post, wait_health  # noqa: E402
from app.solver import Projector, Seam, verify_assignment  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def reset(base: str) -> None:
    try:
        post("/api/admin/reset", {"confirm": True}, base_url=base)
    except HttpError as exc:
        if exc.status == 403:
            raise SystemExit("服务未启用 DOME_ENABLE_RESET=true，并发脚本需要重置接口") from exc
        raise


def setup_ring(base: str, n: int) -> None:
    projectors = [{"machine_no": i, "lo": 0, "hi": 1000} for i in range(1, n + 1)]
    seams = []
    for i in range(1, n):
        seams.append({"a": i, "b": i + 1, "dmin": -5, "dmax": 5})
    seams.append({"a": n, "b": 1, "dmin": -5, "dmax": 5})  # 环形闭合
    s, r = post("/api/projectors/bulk", {"projectors": projectors}, base_url=base)
    assert s == 201, r
    s, r = post("/api/seams/bulk", {"seams": seams}, base_url=base)
    assert s == 201, r
    print(f"  已录入 {n} 台投影机与 {n} 条环形接缝（相邻档差 ∈ [-5,5]）")


def phase_same_machine_race(base: str, workers: int) -> None:
    print(f"\n[阶段1] 同一机号 1 的 {workers} 线程屏障并发领单")
    barrier = threading.Barrier(workers)
    results: list[dict] = []
    errors: list[str] = []
    lock = threading.Lock()

    def one(t: int) -> dict:
        barrier.wait()  # 尽量让所有请求同时发出
        current = 500 + (t % 13) * 7
        try:
            status, resp = post("/api/orders/dispatch",
                                {"machine_no": 1, "current_level": current},
                                base_url=base, timeout=60)
            return {"t": t, "status": status, "order": resp["order"]}
        except HttpError as exc:
            with lock:
                errors.append(f"t={t} HTTP {exc.status}: {json.dumps(exc.payload, ensure_ascii=False)[:300]}")
            return {"t": t, "status": exc.status, "error": exc.payload}

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(one, t) for t in range(workers)]
        for f in as_completed(futs):
            results.append(f.result())
    elapsed = time.time() - t0

    check("全部并发请求返回 200/201（无 409/500）",
          not errors and all(r["status"] in (200, 201) for r in results),
          f"errors={errors[:3]}")
    ids = {r["order"]["id"] for r in results if "order" in r}
    gears = {r["order"]["dispatch_gear"] for r in results if "order" in r}
    order_nos = {r["order"]["order_no"] for r in results if "order" in r}
    check("24 个并发请求只对应同一张工单（id/order_no 唯一）",
          len(ids) == 1 and len(order_nos) == 1, f"ids={ids} order_nos={order_nos}")
    check("所有响应返回同一固定档位", len(gears) == 1, f"gears={gears}")
    created = [r for r in results if r["status"] == 201]
    reissued = [r for r in results if r["status"] == 200]
    print(f"  耗时 {elapsed:.3f}s；首单创建 {len(created)} 个(期望1)，重领返回 {len(reissued)} 个；"
          f"工单 {next(iter(order_nos), '?')} 档位 {next(iter(gears), '?')}")
    check("恰好一个请求拿到 201 首单", len(created) == 1, f"created={len(created)}")


def phase_many_machines(base: str, n: int, calls_per_machine: int) -> None:
    total = n * calls_per_machine
    print(f"\n[阶段2] {n} 台机 × {calls_per_machine} 次领单 = {total} 个并发请求（16 线程池）")
    # 确定性伪随机当前档
    seed = 20261201
    currents: dict[int, int] = {}
    for m in range(1, n + 1):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        currents[m] = seed % 1001

    tasks = [(m, currents[m] + (k * 37 % 50) - 25) for m in range(1, n + 1)
             for k in range(calls_per_machine)]
    results: list[dict] = []
    errors: list[str] = []
    lock = threading.Lock()

    def one(task: tuple[int, int]) -> dict:
        m, cur = task
        try:
            status, resp = post("/api/orders/dispatch",
                                {"machine_no": m, "current_level": cur},
                                base_url=base, timeout=60)
            return {"machine": m, "current": cur, "status": status, "order": resp["order"]}
        except HttpError as exc:
            with lock:
                errors.append(f"m={m} cur={cur} HTTP {exc.status}: "
                              f"{json.dumps(exc.payload, ensure_ascii=False)[:300]}")
            return {"machine": m, "current": cur, "status": exc.status, "error": exc.payload}

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(one, t) for t in tasks]
        for f in as_completed(futs):
            results.append(f.result())
    elapsed = time.time() - t0

    check("128 个并发领单全部成功", not errors, f"errors={errors[:3]}")

    by_machine: dict[int, dict] = {}
    for r in results:
        if "order" not in r:
            continue
        m = r["machine"]
        if m in by_machine:
            prev = by_machine[m]
            check_m = (prev["id"] == r["order"]["id"] and
                       prev["dispatch_gear"] == r["order"]["dispatch_gear"])
            if not check_m:
                check(f"机号{m} 并发响应一致", False,
                      f"prev={prev['id']}/{prev['dispatch_gear']} cur={r['order']['id']}/{r['order']['dispatch_gear']}")
        else:
            by_machine[m] = r["order"]

    check(f"每台机恰好一张工单（共 {n} 张）", len(by_machine) == n, f"got {len(by_machine)}")

    # 独立用求解器复核终态：所有已发档位（全部机号都已发）必须满足全部接缝
    _, state = get("/api/state", base_url=base)
    ps = [Projector(p["machine_no"], p["lo"], p["hi"]) for p in state["projectors"]]
    seams = [Seam(s["a"], s["b"], s["dmin"], s["dmax"], id=s["id"]) for s in state["seams"]]
    assignment = {o["machine_no"]: o["dispatch_gear"] for o in state["orders"]}
    violations = verify_assignment(assignment, ps, seams)
    check("并发领单终态：32 个固定档满足全部环形接缝与范围", not violations,
          f"violations={violations[:5]}")
    check("工单总数 = 机台数且全部 dispatched",
          len(state["orders"]) == n and all(o["status"] == "dispatched" for o in state["orders"]),
          f"orders={len(state['orders'])}")

    gears = sorted(assignment.items())
    print(f"  并发领单总耗时 {elapsed:.3f}s（{total} 请求）")
    print("  各机最终固定档（机号:档位）：")
    line = "  " + " ".join(f"{m}:{g}" for m, g in gears)
    print(line)
    # 环上相邻差值
    diffs = [assignment[i + 1] - assignment[i] for i in range(1, n)] + [assignment[1] - assignment[n]]
    print(f"  环向差值序列：{diffs}")
    check("所有环向差值都在 [-5,5] 闭区间", all(-5 <= d <= 5 for d in diffs), f"diffs={diffs}")
    return state


def phase_concurrent_complete(base: str, n: int) -> None:
    print(f"\n[阶段3] {n} 线程屏障并发报完工（按机号），外加 4 次重复上报")
    barrier = threading.Barrier(n)
    errors: list[str] = []
    ok = {"count": 0}
    lock = threading.Lock()

    def complete(m: int) -> None:
        barrier.wait()
        try:
            status, resp = post("/api/orders/complete", {"machine_no": m}, base_url=base, timeout=60)
            assert status == 200 and resp["order"]["status"] == "completed"
            with lock:
                ok["count"] += 1
        except HttpError as exc:
            with lock:
                errors.append(f"complete m={m} HTTP {exc.status}: {exc.payload}")

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=n) as pool:
        futs = [pool.submit(complete, m) for m in range(1, n + 1)]
        for f in as_completed(futs):
            f.result()
    # 重复完工（幂等）
    for m in (1, 1, n, n):
        status, resp = post("/api/orders/complete", {"machine_no": m}, base_url=base)
        assert status == 200 and resp["order"]["status"] == "completed"
    elapsed = time.time() - t0

    check("32 个并发完工全部成功", not errors and ok["count"] == n, f"errors={errors[:3]} ok={ok['count']}")
    _, state = get("/api/state", base_url=base)
    check("最终全部工单 status=completed",
          len(state["orders"]) == n and all(o["status"] == "completed" for o in state["orders"]))
    print(f"  并发完工耗时 {elapsed:.3f}s；重复上报 4 次均幂等返回 completed")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--machines", type=int, default=32)
    parser.add_argument("--calls-per-machine", type=int, default=4)
    parser.add_argument("--race-workers", type=int, default=24)
    args = parser.parse_args()
    base = args.base_url

    print("=" * 78)
    print("并发领单 / 并发报完工 自测（真实 HTTP + SQLite WAL + IMMEDIATE 写事务）")
    print(f"服务：{base}")
    print("=" * 78)
    wait_health(base)
    reset(base)
    setup_ring(base, args.machines)
    phase_same_machine_race(base, args.race_workers)
    phase_many_machines(base, args.machines, args.calls_per_machine)
    phase_concurrent_complete(base, args.machines)

    print("\n" + "=" * 78)
    print(f"并发自测结束：通过 {PASS} 项，失败 {FAIL} 项。")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
