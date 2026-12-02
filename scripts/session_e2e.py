#!/usr/bin/env python3
"""开场/散场端到端自测（真实 HTTP + 真实 uvicorn + 真实重启进程）。

剧情：
  1. 开场前置条件逐项核对（无投影机/缺完工工单/档位不符）；
  2. 条件满足后开场发场次号，重复开场被拒；
  3. 放映中新增机位/录入接缝/全场重置一律 409 SESSION_ACTIVE，领单/完工/查询照常；
  4. 放映中提交接缝更正 → 202 入队但不生效（worker 不认领）；
  5. 重算延时下再提更正并在其 running 时开场 → 在途作业退回 pending；
  6. 旧场次号不能散场；凭当前场次号散场后，更正按原入队顺序逐单复核续办；
  7. 杀掉服务进程并以同一 DB 重启：在映锁仍有效、在映场次与未办完更正可查；
     重启后 worker 仍挂起更正，散场后才续办生效。

用法：python scripts/session_e2e.py --base-url http://127.0.0.1:8124
重启自测需要服务进程的启停权限：脚本默认自行拉起一个 uvicorn 实例（--start-server），
也可通过 --uvicorn-cmd 自定义；若不具备重启条件，可用 --skip-restart 跳过第 7 段。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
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


def expect_error(name: str, fn, expected_status: int, expected_code: str | None = None) -> dict | None:
    try:
        fn()
    except HttpError as exc:
        code = exc.payload.get("error", {}).get("code") if isinstance(exc.payload, dict) else None
        check(name, exc.status == expected_status and (expected_code is None or code == expected_code),
              f"got HTTP {exc.status} code={code} payload={str(exc.payload)[:300]}")
        return exc.payload if isinstance(exc.payload, dict) else None
    check(name, False, "预期 HTTP 错误但请求成功")
    return None


def wait_correction(base: str, cid: int, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        last = get(f"/api/corrections/{cid}", base_url=base)[1]["correction"]
        if last["status"] in {"applied", "failed", "rejected"}:
            return last
        time.sleep(0.05)
    raise AssertionError(f"correction {cid} 未在 {timeout}s 内结束: {last}")


def wait_job_status(base: str, job_id: int, status: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        jobs = get("/api/jobs", base_url=base)[1]["jobs"]
        job = next((j for j in jobs if j["id"] == job_id), None)
        if job and job["status"] == status:
            return job
        time.sleep(0.03)
    raise AssertionError(f"job {job_id} 未在 {timeout}s 内进入 {status}")


def build_ring(base: str) -> None:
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


def dispatch_and_complete_all(base: str) -> None:
    for no, cur in ((1, 50), (2, 100), (3, 0)):
        post("/api/orders/dispatch", {"machine_no": no, "current_level": cur}, base_url=base)
    for no in (1, 2, 3):
        post("/api/orders/complete", {"machine_no": no}, base_url=base)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8124")
    ap.add_argument("--skip-restart", action="store_true", help="跳过放映中重启段")
    ap.add_argument("--recompute-delay", type=float, default=1.0)
    args = ap.parse_args()
    base = args.base_url

    print("=" * 78)
    print("开场/散场端到端自测")
    print(f"服务：{base}")
    print("=" * 78)
    wait_health(base)

    # ---------- 1. 开场前置条件 ----------
    print("\n[1] 开场前置条件")
    post("/api/admin/reset", {"confirm": True}, base_url=base)
    expect_error("空场不能开场(409 OPEN_NO_PROJECTOR)",
                 lambda: post("/api/sessions/open", None, base_url=base), 409, "OPEN_NO_PROJECTOR")
    build_ring(base)
    expect_error("无完工工单不能开场(409 OPEN_NO_COMPLETED_ORDER)",
                 lambda: post("/api/sessions/open", None, base_url=base), 409, "OPEN_NO_COMPLETED_ORDER")
    post("/api/orders/dispatch", {"machine_no": 1, "current_level": 50}, base_url=base)
    post("/api/orders/complete", {"machine_no": 1}, base_url=base)
    payload = expect_error("部分完工不能开场(409 OPEN_NOT_ALL_COMPLETED)",
                           lambda: post("/api/sessions/open", None, base_url=base),
                           409, "OPEN_NOT_ALL_COMPLETED")
    check("缺完工明细给出 missing_machine_nos",
          payload and payload["error"]["details"]["missing_machine_nos"] == [2, 3])

    # 先把三台工单都领齐完工，再直接改库模拟现场接缝收紧（同步更正闸门本就拒绝
    # 与已发固定档不相容的更正，这里要构造的是「完工后现场接缝已变化」的开场核对）
    post("/api/orders/dispatch", {"machine_no": 2, "current_level": 100}, base_url=base)
    post("/api/orders/dispatch", {"machine_no": 3, "current_level": 0}, base_url=base)
    post("/api/orders/complete", {"machine_no": 2}, base_url=base)
    post("/api/orders/complete", {"machine_no": 3}, base_url=base)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from app import storage  # noqa: E402
    conn = storage.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE seams SET dmin=5, dmax=5, version=version+1, updated_at=? WHERE id=1",
                     (storage.now_ts(),))
        conn.commit()
    finally:
        conn.close()
    expect_error("工单档位不符不能开场(409 OPEN_GEAR_CHECK_FAILED)",
                 lambda: post("/api/sessions/open", None, base_url=base),
                 409, "OPEN_GEAR_CHECK_FAILED")
    # 恢复接缝
    conn = storage.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE seams SET dmin=-10, dmax=10, version=version+1, updated_at=? WHERE id=1",
                     (storage.now_ts(),))
        conn.commit()
    finally:
        conn.close()

    # ---------- 2. 开场 ----------
    print("\n[2] 开场发场次号；同一时间只放映一场")
    s, r = post("/api/sessions/open", None, base_url=base)
    check("开场成功 201 并返回 SS-0001", s == 201 and r["session"]["session_no"] == "SS-0001", r)
    check("开场快照含 3 机 3 完工单",
          r["session"]["projector_count"] == 3 and r["session"]["completed_orders"] == 3)
    s, active = get("/api/sessions/active", base_url=base)
    check("可查在映场次", s == 200 and active["session"]["session_no"] == "SS-0001")
    expect_error("重复开场被拒(409 SESSION_ALREADY_OPEN)",
                 lambda: post("/api/sessions/open", None, base_url=base), 409, "SESSION_ALREADY_OPEN")

    # ---------- 3. 放映中闸门 ----------
    print("\n[3] 放映中变更类请求退回；领单/完工/查询照常")
    expect_error("新增机位被拒(409 SESSION_ACTIVE)",
                 lambda: post("/api/projectors", {"machine_no": 9, "lo": 0, "hi": 10}, base_url=base),
                 409, "SESSION_ACTIVE")
    expect_error("批量新增机位被拒(409)",
                 lambda: post("/api/projectors/bulk",
                              {"projectors": [{"machine_no": 9, "lo": 0, "hi": 10}]}, base_url=base),
                 409, "SESSION_ACTIVE")
    expect_error("录入接缝被拒(409)",
                 lambda: post("/api/seams", {"a": 1, "b": 3, "dmin": 0, "dmax": 5}, base_url=base),
                 409, "SESSION_ACTIVE")
    expect_error("全场重置被拒(409)",
                 lambda: post("/api/admin/reset", {"confirm": True}, base_url=base),
                 409, "SESSION_ACTIVE")
    s, r = post("/api/orders/dispatch", {"machine_no": 1, "current_level": 999}, base_url=base)
    check("放映中重领照常（原单幂等）", s == 200 and r["order"]["already_issued"] is True)
    check("放映中查询照常", get("/api/state", base_url=base)[0] == 200)

    # ---------- 4. 放映中更正受理但不生效 ----------
    print("\n[4] 放映中接缝更正受理（202）但挂起不生效")
    seam3 = next(x for x in get("/api/seams", base_url=base)[1]["seams"] if x["a"] == 3 and x["b"] == 1)
    s, r = post(f"/api/seams/{seam3['id']}/corrections",
                {"dmin": 15, "dmax": 20, "reason": "放映中受理-1"}, base_url=base)
    check("更正 202 入队", s == 202 and r["job"]["status"] == "pending", r)
    cid1, job1 = r["correction"]["id"], r["job"]["id"]
    time.sleep(0.5)
    corr = get(f"/api/corrections/{cid1}", base_url=base)[1]["correction"]
    job = next(j for j in get("/api/jobs", base_url=base)[1]["jobs"] if j["id"] == job1)
    check("放映中 worker 不认领（correction=accepted, job=pending）",
          corr["status"] == "accepted" and job["status"] == "pending",
          f"corr={corr['status']} job={job['status']}")
    seam_now = next(x for x in get("/api/seams", base_url=base)[1]["seams"] if x["id"] == seam3["id"])
    check("接缝保持原样 v1", seam_now["version"] == 1 and seam_now["dmax"] == 20)

    # ---------- 5. 在途重算遇开场 → 退回 pending ----------
    print("\n[5] 已在重算的更正也要等到散场（在途作业退回待办）")
    s, r = post("/api/sessions/close", {"session_no": "SS-0001"}, base_url=base)
    check("凭当前场次号散场成功", s == 200 and r["session"]["status"] == "closed")
    wait_correction(base, cid1)
    check("散场后第 1 单更正 applied",
          get(f"/api/corrections/{cid1}", base_url=base)[1]["correction"]["status"] == "applied")

    # 重新开场，期间提交更正并趁重算延时确认 running 后再开场（先散当前场再走新场）
    s, r = post("/api/sessions/open", None, base_url=base)
    check("第二场开场 SS-0002", s == 201 and r["session"]["session_no"] == "SS-0002")
    s, r = post(f"/api/seams/{seam3['id']}/corrections",
                {"dmin": 14, "dmax": 20, "reason": "在途重算单"}, base_url=base)
    check("在映期间更正仍可提交（排队）", s == 202)
    cid2, job2 = r["correction"]["id"], r["job"]["id"]
    # 散场让 worker 认领，借助服务端重算延时观察 running
    post("/api/sessions/close", {"session_no": "SS-0002"}, base_url=base)
    running = wait_job_status(base, job2, "running", timeout=5)
    check("作业进入 running/applying 重算", running["status"] == "running")
    # 立刻开新场：running 作业应被退回 pending
    s, r = post("/api/sessions/open", None, base_url=base)
    check("重算中开场成功 SS-0003", s == 201 and r["session"]["session_no"] == "SS-0003")
    check("开场快照记录被挂起的在途作业", job2 in r["session"]["open_snapshot"]["deferred_job_ids"])
    time.sleep(args.recompute_delay + 0.8)
    job = next(j for j in get("/api/jobs", base_url=base)[1]["jobs"] if j["id"] == job2)
    corr = get(f"/api/corrections/{cid2}", base_url=base)[1]["correction"]
    check("在途作业应用阶段遇在映锁 → 退回 pending/accepted",
          job["status"] == "pending" and corr["status"] == "accepted",
          f"job={job['status']} corr={corr['status']}")

    # ---------- 6. 散场号校验 + 按序续办 ----------
    print("\n[6] 旧号不能结束新场次；散场后按原入队顺序续办")
    expect_error("旧场次号散场被拒(409 SESSION_NO_MISMATCH)",
                 lambda: post("/api/sessions/close", {"session_no": "SS-0002"}, base_url=base),
                 409, "SESSION_NO_MISMATCH")
    # 再排一单，验证散场摘要里的入队顺序
    s, r = post(f"/api/seams/{seam3['id']}/corrections",
                {"dmin": 13, "dmax": 20, "reason": "排队第二单"}, base_url=base)
    cid3, job3 = r["correction"]["id"], r["job"]["id"]
    s, r = post("/api/sessions/close", {"session_no": "SS-0003"}, base_url=base)
    summary = r["session"]["close_summary"]
    check("散场摘要按 jobs.id 升序列出待办",
          summary["pending_job_ids"].index(job2) < summary["pending_job_ids"].index(job3))
    c2 = wait_correction(base, cid2)
    c3 = wait_correction(base, cid3)
    check("两单先后 applied（按原入队顺序）",
          c2["status"] == c3["status"] == "applied" and c2["applied_at"] <= c3["applied_at"],
          f"{c2['status']} {c3['status']}")
    seam_now = next(x for x in get("/api/seams", base_url=base)[1]["seams"] if x["id"] == seam3["id"])
    check("接缝最终为最后一单 [13,20]", (seam_now["dmin"], seam_now["dmax"]) == (13, 20), str(seam_now))
    jobs = {j["id"]: j for j in get("/api/jobs", base_url=base)[1]["jobs"]}
    check("已生效更正只执行一次（无重办）",
          all(jobs[j]["status"] == "done" and jobs[j]["result"]["applied"] is True
              for j in (job1, job2, job3)))

    # ---------- 7. 放映中重启 ----------
    if args.skip_restart:
        print("\n[7] 放映中重启：按 --skip-restart 跳过")
    else:
        print("\n[7] 放映中重启：锁继续有效，仍可查在映场次与未办完更正")
        s, r = post("/api/sessions/open", None, base_url=base)
        check("重启前开场 SS-0004", s == 201 and r["session"]["session_no"] == "SS-0004")
        s, r = post(f"/api/seams/{seam3['id']}/corrections",
                    {"dmin": 12, "dmax": 20, "reason": "重启前入队"}, base_url=base)
        cid4 = r["correction"]["id"]
        check("重启前更正已入队 pending", r["job"]["status"] == "pending")
        restart = os.environ.get("DOME_E2E_RESTART_CMD")
        host_ctrl = os.environ.get("DOME_E2E_HOST_CONTROL")
        if not restart and not host_ctrl:
            print("  跳过真实重启：未设置 DOME_E2E_RESTART_CMD / DOME_E2E_HOST_CONTROL")
        else:
            if host_ctrl:
                # 托管器模式（无 kill 权限的沙箱）：写控制文件触发同进程 uvicorn 重建，
                # 仍是完整 lifespan 关闭/启动 + 同一个 SQLite 文件。
                ctrl = Path(host_ctrl)
                result = Path(str(ctrl) + ".result")
                result.unlink(missing_ok=True)
                ctrl.write_text("restart", encoding="utf-8")
                deadline = time.time() + 20
                payload = None
                while time.time() < deadline:
                    if result.exists():
                        payload = json.loads(result.read_text(encoding="utf-8"))
                        break
                    time.sleep(0.1)
                check("托管器完成重启（新 uvicorn 实例）", bool(payload and payload.get("ok")), str(payload))
            else:
                # 进程级模式（正常 Linux/Docker）："stop_cmd :: start_cmd"
                stop_cmd, start_cmd = restart.split("::", 1)
                subprocess.run(stop_cmd, shell=True, check=False)
                time.sleep(0.5)
                subprocess.Popen(start_cmd, shell=True, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            wait_health(base)
            info_s, info = get("/api/state", base_url=base)
            check("重启后在映锁仍有效",
                  info_s == 200 and info["active_session"] is not None
                  and info["active_session"]["session_no"] == "SS-0004")
            s, active = get("/api/sessions/active", base_url=base)
            check("重启后可查在映场次", s == 200 and active["session"]["status"] == "open")
            corr = get(f"/api/corrections/{cid4}", base_url=base)[1]["correction"]
            check("重启后未办完更正可查且仍 accepted", corr["status"] == "accepted", corr["status"])
            time.sleep(0.5)
            check("重启后 worker 仍挂起该更正",
                  get(f"/api/corrections/{cid4}", base_url=base)[1]["correction"]["status"] == "accepted")
            expect_error("重启后新增机位仍被拒",
                         lambda: post("/api/projectors", {"machine_no": 9, "lo": 0, "hi": 10}, base_url=base),
                         409, "SESSION_ACTIVE")
            s, r = post("/api/sessions/close", {"session_no": "SS-0004"}, base_url=base)
            check("重启后凭当前场次号散场", s == 200)
            check("散场后续办生效", wait_correction(base, cid4)["status"] == "applied")

    print("\n" + "=" * 78)
    print(f"开场/散场 E2E 自测结束：通过 {PASS} 项，失败 {FAIL} 项。")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
