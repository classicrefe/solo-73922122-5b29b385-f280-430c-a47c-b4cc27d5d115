#!/usr/bin/env python3
"""「在 /docs 演示领单后更正被退回」的可复现脚本。

它按 Swagger UI(/docs) 上的点击顺序调用同一批 REST 接口，打印每一步的
请求与响应，并对关键结果做断言。可直接对 Docker Compose 启动的服务运行：

    docker compose up -d --build
    python3 scripts/demo_reject_correction.py --base-url http://127.0.0.1:8000

脚本只依赖标准库（并复用 app/demo.py 的场景常量）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # dome_client
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # app

from dome_client import HttpError, get, post, wait_health  # noqa: E402
from app import demo  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ 断言通过：{name}")
    else:
        FAIL += 1
        print(f"  ❌ 断言失败：{name} {detail}")


def pretty(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def step(title: str, method: str, path: str, body: object = None) -> None:
    print("\n" + "=" * 78)
    print(f"▶ {title}")
    print(f"  {method} {path}")
    if body is not None:
        print("  请求体：")
        for line in pretty(body).splitlines():
            print(f"    {line}")


def main() -> int:
    parser = argparse.ArgumentParser(description="/docs 领单后更正被退回 演示")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--no-reset", action="store_true", help="不调用 admin/reset（服务未开重置时使用）")
    args = parser.parse_args()
    base = args.base_url

    print("=" * 78)
    print("球幕调光发单服务 · /docs 剧情演示")
    print(f"目标：领单固定 1 号机 44 档 → 提交收紧环形接缝的更正 → 服务退回(409)")
    print(f"服务地址：{base}  交互文档：{base}/docs")
    print("=" * 78)

    wait_health(base)
    status, health = get("/api/health", base_url=base)
    print(f"[0] GET /api/health → {status} {pretty(health)}")

    if not args.no_reset:
        step("清空旧演示数据（/docs 中对应 POST /api/admin/reset）", "POST", "/api/admin/reset", {"confirm": True})
        try:
            status, resp = post("/api/admin/reset", {"confirm": True}, base_url=base)
            print(f"  → {status} {pretty(resp)}")
        except HttpError as exc:
            print(f"  → {exc.status} {pretty(exc.payload)}")
            print("  （重置不可用则继续：脚本将改用固定机号并依赖全新库；若数据已存在请用全新卷启动）")

    # 1) 录入投影机
    step("录入 3 台投影机的整数可调档位范围（POST /api/projectors/bulk）",
         "POST", "/api/projectors/bulk", {"projectors": demo.DEMO_PROJECTORS})
    status, resp = post("/api/projectors/bulk", {"projectors": demo.DEMO_PROJECTORS}, base_url=base)
    print(f"  → {status}，录入 {resp['created']} 台：")
    print("  " + pretty(resp["projectors"]).replace("\n", "\n  "))
    check("投影机录入 3 台", status == 201 and resp["created"] == 3)

    # 2) 录入环形接缝
    step("按顺序录入 3 条接缝（POST /api/seams/bulk）；第 3 条是 3→1 的环形闭合边",
         "POST", "/api/seams/bulk", {"seams": demo.DEMO_SEAMS})
    status, resp = post("/api/seams/bulk", {"seams": demo.DEMO_SEAMS}, base_url=base)
    print(f"  → {status}")
    for s in resp["seams"]:
        print(f"    接缝#{s['id']} 顺序{s['ordinal']}: 机号{s['a']}→机号{s['b']} "
              f"x{s['b']}-x{s['a']} ∈ [{s['dmin']}, {s['dmax']}] (version {s['version']})")
    check("接缝录入 3 条且顺序正确", status == 201 and [s["ordinal"] for s in resp["seams"]] == [1, 2, 3])

    _, state = get("/api/state", base_url=base)
    closing = next(s for s in state["seams"] if s["a"] == 3 and s["b"] == 1)
    seam3_id = closing["id"]
    print(f"\n  环形闭合接缝为接缝 #{seam3_id}（机号3→机号1，[{closing['dmin']},{closing['dmax']}]）")

    # 3) 领单：机号1 当前 50
    dispatch_body = {"machine_no": demo.DEMO_DISPATCH_MACHINE, "current_level": demo.DEMO_DISPATCH_CURRENT}
    step("技师在 1 号机位领单，上报当前档位 50（POST /api/orders/dispatch）",
         "POST", "/api/orders/dispatch", dispatch_body)
    status, resp = post("/api/orders/dispatch", dispatch_body, base_url=base)
    print(f"  → {status} {pretty(resp)}")
    order = resp["order"]
    check("领单成功 201", status == 201)
    check("最近可行档为 44（区间 [0,44]，50 被夹到上界）",
          order["dispatch_gear"] == demo.DEMO_EXPECTED_GEAR and order["feasible_hi"] == 44,
          f"实际 gear={order['dispatch_gear']} interval=[{order['feasible_lo']},{order['feasible_hi']}]")
    check("工单状态 dispatched", order["status"] == "dispatched" and not order["already_issued"])
    order_id = order["id"]
    fixed_gear = order["dispatch_gear"]

    # 4) 重领给原单
    step("同一机位再次领单（重领必须返回原单，档位不变）", "POST", "/api/orders/dispatch",
         {"machine_no": 1, "current_level": 999})
    status, resp = post("/api/orders/dispatch", {"machine_no": 1, "current_level": 999}, base_url=base)
    print(f"  → {status}，already_issued={resp['order']['already_issued']}，"
          f"order_no={resp['order']['order_no']}，gear={resp['order']['dispatch_gear']}")
    check("重领返回同一工单且档位仍为 44",
          status == 200 and resp["order"]["id"] == order_id and resp["order"]["dispatch_gear"] == fixed_gear)

    # 5) 提交更正 → 退回
    corr_path = f"/api/seams/{seam3_id}/corrections"
    step(f"提交接缝更正：把闭合接缝 #{seam3_id} 改为 [{demo.DEMO_REJECTED_CORRECTION['dmin']},"
         f"{demo.DEMO_REJECTED_CORRECTION['dmax']}]（POST {corr_path}）",
         "POST", corr_path, demo.DEMO_REJECTED_CORRECTION)
    rejected_seen = False
    try:
        status, resp = post(corr_path, demo.DEMO_REJECTED_CORRECTION, base_url=base)
        print(f"  → 意外成功 {status}: {pretty(resp)}")
    except HttpError as exc:
        status = exc.status
        resp = exc.payload
        print(f"  → HTTP {status}（这正是 /docs 中看到的退回响应）")
        print("  " + pretty(resp).replace("\n", "\n  "))
        rejected_seen = status == 409 and resp.get("error", {}).get("code") == "CORRECTION_REJECTED"
        conflict = resp.get("error", {}).get("details", {}).get("conflict", {})
        check("退回状态码 409 且错误码 CORRECTION_REJECTED", rejected_seen)
        check("负环权为 -1（24+19-44）", conflict.get("cycle_total_weight") == -1,
              f"实际 cycle_total_weight={conflict.get('cycle_total_weight')}")
        if conflict.get("cycle"):
            print("  冲突环解释：")
            for item in conflict["cycle"]:
                print(f"    - {item['constraint']}  [边权 {item['weight']}]")

    # 6) 原接缝与工单照用
    _, seams_after = get("/api/seams", base_url=base)
    seam3_now = next(s for s in seams_after["seams"] if s["id"] == seam3_id)
    _, orders_after = get("/api/orders", base_url=base)
    order_now = next(o for o in orders_after["orders"] if o["id"] == order_id)
    print("\n  退回后现场状态核对：")
    print(f"    接缝#{seam3_id} 仍为 x3→x1 ∈ [{seam3_now['dmin']},{seam3_now['dmax']}]，version={seam3_now['version']}")
    print(f"    工单 {order_now['order_no']} 仍为机号{order_now['machine_no']} 固定档 "
          f"{order_now['dispatch_gear']}，status={order_now['status']}")
    check("原接缝未被修改（仍 [-20,20]，version=1）",
          seam3_now["dmin"] == -20 and seam3_now["dmax"] == 20 and seam3_now["version"] == 1)
    check("原工单照用（44 档）", order_now["dispatch_gear"] == 44 and order_now["status"] == "dispatched")

    # 7) 对照：相容更正被受理并异步应用
    step("对照：提交相容更正 [15,20]（环权 24+20-44=0），应 202 受理并由后台应用",
         "POST", corr_path, demo.DEMO_ACCEPTED_CORRECTION)
    status, resp = post(corr_path, demo.DEMO_ACCEPTED_CORRECTION, base_url=base)
    print(f"  → {status}：{resp['message']}")
    cid = resp["correction"]["id"]
    final_corr = None
    for _ in range(50):
        _, cresp = get(f"/api/corrections/{cid}", base_url=base)
        final_corr = cresp["correction"]
        if final_corr["status"] in {"applied", "failed", "rejected"}:
            break
        time.sleep(0.1)
    print(f"  更正单 #{cid} 最终状态：{final_corr['status']}")
    check("相容更正最终 applied", final_corr["status"] == "applied",
          f"status={final_corr['status']} reject={final_corr.get('reject_reason')}")
    _, seams_after2 = get("/api/seams", base_url=base)
    seam3_new = next(s for s in seams_after2["seams"] if s["id"] == seam3_id)
    check("接缝已更新为 [15,20] 且 version=2",
          seam3_new["dmin"] == 15 and seam3_new["dmax"] == 20 and seam3_new["version"] == 2,
          f"实际 [{seam3_new['dmin']},{seam3_new['dmax']}] v{seam3_new['version']}")

    # 8) 后续机位领单的确定性结果
    step("更正生效后，机号2 以当前档 100 领单（唯一可行档应为 34）", "POST", "/api/orders/dispatch",
         {"machine_no": 2, "current_level": 100})
    status, resp = post("/api/orders/dispatch", {"machine_no": 2, "current_level": 100}, base_url=base)
    print(f"  → {status} gear={resp['order']['dispatch_gear']} interval="
          f"[{resp['order']['feasible_lo']},{resp['order']['feasible_hi']}]")
    check("机号2 固定档 = 34", resp["order"]["dispatch_gear"] == 34)

    step("机号3 以当前档 0 领单（唯一可行档应为 24）", "POST", "/api/orders/dispatch",
         {"machine_no": 3, "current_level": 0})
    status, resp = post("/api/orders/dispatch", {"machine_no": 3, "current_level": 0}, base_url=base)
    print(f"  → {status} gear={resp['order']['dispatch_gear']} interval="
          f"[{resp['order']['feasible_lo']},{resp['order']['feasible_hi']}]")
    check("机号3 固定档 = 24", resp["order"]["dispatch_gear"] == 24)

    # 9) 不分先后报完工（故意先报 3 号）
    step("报完工可不分先后：先报机号3，再按工单 ID 报机号1，最后报机号2", "POST", "/api/orders/complete",
         {"machine_no": 3})
    s1, r1 = post("/api/orders/complete", {"machine_no": 3}, base_url=base)
    print(f"  机号3 → {s1} status={r1['order']['status']} completed_at={r1['order']['completed_at']}")
    s2, r2 = post(f"/api/orders/{order_id}/complete", {}, base_url=base)
    print(f"  工单#{order_id}(机号1) → {s2} status={r2['order']['status']}")
    o2 = next(o for o in get("/api/orders", base_url=base)[1]["orders"] if o["machine_no"] == 2)
    s3, r3 = post(f"/api/orders/{o2['id']}/complete", None, base_url=base)
    print(f"  工单#{o2['id']}(机号2) → {s3} status={r3['order']['status']}")
    check("三个工单均可按任意顺序完工",
          r1["order"]["status"] == "completed" and r2["order"]["status"] == "completed" and r3["order"]["status"] == "completed")
    s4, r4 = post("/api/orders/complete", {"machine_no": 1}, base_url=base)
    check("重复报完工幂等", s4 == 200 and r4["order"]["status"] == "completed")

    print("\n" + "=" * 78)
    print(f"演示结束：通过 {PASS} 项断言，失败 {FAIL} 项。")
    print("在浏览器打开 " + base + "/docs 可手动复现以上全部调用（Swagger UI）。")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
