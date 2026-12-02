#!/usr/bin/env python3
"""API 综合端到端自测：业务规则、校验、无解提示、更正流水线与异步不阻塞。

与 demo_reject_correction.py 的区别：本脚本覆盖边界规则与并发时序，
并可用 --recompute-delay 配合以 DOME_RECOMPUTE_DELAY_SECONDS 启动的服务
验证「领单不等待接缝更正算完」。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dome_client import HttpError, get, post, wait_health  # noqa: E402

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


def expect_http_error(name: str, fn, expected_status: int, expected_code: str | None = None) -> None:
    try:
        fn()
    except HttpError as exc:
        code = exc.payload.get("error", {}).get("code") if isinstance(exc.payload, dict) else None
        check(name, exc.status == expected_status and (expected_code is None or code == expected_code),
              f"got HTTP {exc.status} code={code} payload={exc.payload}")
        return
    check(name, False, "预期 HTTP 错误但请求成功")


def wait_correction(base: str, cid: int, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        _, resp = get(f"/api/corrections/{cid}", base_url=base)
        last = resp["correction"]
        if last["status"] in {"applied", "failed", "rejected"}:
            return last
        time.sleep(0.05)
    return last or {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--recompute-delay", type=float, default=0.0,
                    help="服务端 DOME_RECOMPUTE_DELAY_SECONDS 的值，用于异步时序断言")
    args = ap.parse_args()
    base = args.base_url

    print("=" * 78)
    print("API 综合端到端自测")
    print(f"服务：{base}（更正重算延时配置 {args.recompute_delay}s）")
    print("=" * 78)
    wait_health(base)

    # ---------- 元信息 ----------
    s, h = get("/api/health", base_url=base)
    check("健康检查 200", s == 200 and h["ok"] is True)
    s, root = get("/", base_url=base)
    check("根路径给出 /docs 链接", s == 200 and root.get("docs") == "/docs")

    # ---------- 重置 ----------
    try:
        post("/api/admin/reset", {"confirm": True}, base_url=base)
        reset_ok = True
    except HttpError as exc:
        reset_ok = False
        print(f"  重置不可用：{exc.status}（部分用例将跳过）")
    check("重置接口可用（DOME_ENABLE_RESET=true）", reset_ok)
    if not reset_ok:
        print("  跳过需要干净库的用例；请以 DOME_ENABLE_RESET=true 启动服务后重跑")
        return 1 if FAIL else 0

    # ---------- 录入校验 ----------
    print("\n[1] 录入与参数校验")
    expect_http_error("空批量被拒(422)",
                      lambda: post("/api/projectors/bulk", {"projectors": []}, base_url=base), 422)
    expect_http_error("lo>hi 被拒(422)",
                      lambda: post("/api/projectors", {"machine_no": 1, "lo": 10, "hi": 0}, base_url=base), 422)
    s, _ = post("/api/projectors/bulk",
                {"projectors": [{"machine_no": i, "lo": 0, "hi": 100} for i in range(1, 33)]},
                base_url=base)
    check("批量录入正好 32 台成功", s == 201)
    expect_http_error("第 33 台触发上限(409 PROJECTOR_LIMIT)",
                      lambda: post("/api/projectors", {"machine_no": 33, "lo": 0, "hi": 100}, base_url=base),
                      409, "PROJECTOR_LIMIT")
    expect_http_error("重复机号被拒(409)",
                      lambda: post("/api/projectors", {"machine_no": 1, "lo": 0, "hi": 100}, base_url=base),
                      409, "PROJECTOR_DUPLICATE")
    expect_http_error("dmin>dmax 接缝被拒(422)",
                      lambda: post("/api/seams", {"a": 1, "b": 2, "dmin": 9, "dmax": 1}, base_url=base), 422)
    expect_http_error("同机号接缝被拒(422)",
                      lambda: post("/api/seams", {"a": 1, "b": 1, "dmin": 0, "dmax": 1}, base_url=base), 422)
    expect_http_error("引用未录入机号被拒(422)",
                      lambda: post("/api/seams", {"a": 1, "b": 99, "dmin": 0, "dmax": 1}, base_url=base),
                      422, "UNKNOWN_MACHINE")

    # ---------- 无解不发单 ----------
    print("\n[2] 环形无解时领单提示且不发单")
    post("/api/admin/reset", {"confirm": True}, base_url=base)
    post("/api/projectors/bulk",
         {"projectors": [{"machine_no": 1, "lo": 0, "hi": 100},
                         {"machine_no": 2, "lo": 0, "hi": 100},
                         {"machine_no": 3, "lo": 0, "hi": 100}]}, base_url=base)
    # 环向差值下界和 5 > 0，数学上不可能闭合
    post("/api/seams/bulk", {"seams": [
        {"a": 1, "b": 2, "dmin": 0, "dmax": 10},
        {"a": 2, "b": 3, "dmin": 0, "dmax": 10},
        {"a": 3, "b": 1, "dmin": 5, "dmax": 10},
    ]}, base_url=base)
    try:
        post("/api/orders/dispatch", {"machine_no": 1, "current_level": 50}, base_url=base)
        check("无解领单应返回 409", False)
    except HttpError as exc:
        code = exc.payload["error"]["code"]
        check("无解领单返回 409 NO_COMMON_SOLUTION", exc.status == 409 and code == "NO_COMMON_SOLUTION",
              f"{exc.status} {code}")
    _, orders = get("/api/orders", base_url=base)
    check("无解时未创建任何工单", orders["count"] == 0)

    # ---------- 演示主剧情（精简断言，完整打印见 demo 脚本） ----------
    print("\n[3] 领单后更正被退回（核心规则）")
    post("/api/admin/reset", {"confirm": True}, base_url=base)
    post("/api/projectors/bulk", {"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
        {"machine_no": 3, "lo": 0, "hi": 24},
    ]}, base_url=base)
    post("/api/seams/bulk", {"seams": [
        {"a": 1, "b": 2, "dmin": -10, "dmax": 10},
        {"a": 2, "b": 3, "dmin": -10, "dmax": 10},
        {"a": 3, "b": 1, "dmin": -20, "dmax": 20},
    ]}, base_url=base)
    s, r = post("/api/orders/dispatch", {"machine_no": 1, "current_level": 50}, base_url=base)
    check("机号1 领单 → 44", s == 201 and r["order"]["dispatch_gear"] == 44,
          f"got {s} {r}")
    seam3 = next(x for x in get("/api/seams", base_url=base)[1]["seams"] if x["a"] == 3 and x["b"] == 1)
    try:
        post(f"/api/seams/{seam3['id']}/corrections",
             {"dmin": 15, "dmax": 19, "reason": "e2e reject"}, base_url=base)
        check("不相容更正应被退回", False)
    except HttpError as exc:
        err = exc.payload["error"]
        check("更正退回 409 CORRECTION_REJECTED",
              exc.status == 409 and err["code"] == "CORRECTION_REJECTED", f"{exc.status} {err.get('code')}")
        check("退回响应携带负环解释",
              err["details"]["conflict"]["cycle_total_weight"] == -1)
    seams_now = {x["id"]: x for x in get("/api/seams", base_url=base)[1]["seams"]}
    check("退回后原接缝不变", seams_now[seam3["id"]]["dmax"] == 20 and seams_now[seam3["id"]]["version"] == 1)

    # ---------- 异步流水线 + 不阻塞领单 ----------
    print("\n[4] 更正受理后的异步应用，以及领单不等待更正算完")
    post("/api/admin/reset", {"confirm": True}, base_url=base)
    post("/api/projectors/bulk", {"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
    ]}, base_url=base)
    post("/api/seams", {"a": 1, "b": 2, "dmin": 0, "dmax": 10}, base_url=base)

    t_submit = time.time()
    s, r = post("/api/seams/1/corrections", {"dmin": 0, "dmax": 20, "reason": "放宽"}, base_url=base)
    submit_elapsed = time.time() - t_submit
    check("相容更正同步过闸返回 202 accepted",
          s == 202 and r["correction"]["status"] == "accepted" and r["job"]["status"] == "pending",
          f"status={s} {r}")
    cid = r["correction"]["id"]

    # 立即领单：worker 可能正在「重算延时」中，但领单走已提交的旧接缝，不应等待
    t0 = time.time()
    s, dr = post("/api/orders/dispatch", {"machine_no": 1, "current_level": 50}, base_url=base, timeout=30)
    dispatch_elapsed = time.time() - t0
    check("更正作业未完成时领单照常成功（旧接缝仍有效）",
          s == 201 and dr["order"]["dispatch_gear"] == 50, f"{s} {dr}")
    print(f"  更正提交往返 {submit_elapsed*1000:.0f}ms；并发领单往返 {dispatch_elapsed*1000:.0f}ms；"
          f"服务端重算延时配置 {args.recompute_delay}s")
    if args.recompute_delay > 0:
        check("领单耗时显著小于更正重算延时（未等待算完）",
              dispatch_elapsed < args.recompute_delay * 0.75,
              f"dispatch={dispatch_elapsed:.3f}s delay={args.recompute_delay}s")

    final_corr = wait_correction(base, cid, timeout=args.recompute_delay + 10)
    check("后台作业最终 applied", final_corr.get("status") == "applied",
          f"status={final_corr.get('status')} reason={final_corr.get('reject_reason')}")
    seam1 = get("/api/seams", base_url=base)[1]["seams"][0]
    check("接缝已异步更新为 [0,20] version=2",
          seam1["dmax"] == 20 and seam1["version"] == 2, f"{seam1}")
    jobs = get("/api/jobs", base_url=base)[1]["jobs"]
    check("作业表记录 done 且 result.applied=true",
          any(j["status"] == "done" and (j["result"] or {}).get("applied") is True for j in jobs),
          f"jobs={[(j['id'], j['status'], j['result']) for j in jobs[:3]]}")

    # 更正生效后机号2 按新接缝领单：x2 ∈ [x1, x1+20]=[50,70]，当前 55 → 55
    s, r = post("/api/orders/dispatch", {"machine_no": 2, "current_level": 55}, base_url=base)
    check("更正后新机领单使用新接缝（55 在可行区间 [50,70] 内）",
          s == 201 and r["order"]["dispatch_gear"] == 55 and
          (r["order"]["feasible_lo"], r["order"]["feasible_hi"]) == (50, 70),
          f"{r.get('order')}")

    # ---------- 完工任意顺序 / 幂等 / 未知资源 ----------
    print("\n[5] 完工规则与 404")
    s, r = post("/api/orders/complete", {"machine_no": 2}, base_url=base)
    check("先报机号2完工成功", s == 200 and r["order"]["status"] == "completed")
    o1 = get("/api/orders/by-machine/1", base_url=base)[1]["order"]
    s, r = post(f"/api/orders/{o1['id']}/complete", {}, base_url=base)
    check("再按工单ID报机号1完工成功（不分先后）", s == 200 and r["order"]["status"] == "completed")
    s, r = post("/api/orders/complete", {"machine_no": 2}, base_url=base)
    check("重复完工幂等", s == 200 and r["order"]["status"] == "completed")
    expect_http_error("未知机号领单 404",
                      lambda: post("/api/orders/dispatch", {"machine_no": 999, "current_level": 1}, base_url=base),
                      404, "PROJECTOR_NOT_FOUND")
    expect_http_error("未知工单完工 404",
                      lambda: post("/api/orders/9999/complete", {}, base_url=base), 404, "ORDER_NOT_FOUND")
    expect_http_error("未知接缝更正 404",
                      lambda: post("/api/seams/9999/corrections", {"dmin": 0, "dmax": 1}, base_url=base),
                      404, "SEAM_NOT_FOUND")

    print("\n" + "=" * 78)
    print(f"E2E 自测结束：通过 {PASS} 项，失败 {FAIL} 项。")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
