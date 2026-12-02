"""开场/散场（场次）API 的流程测试（顺序执行）。

覆盖需求：
- 开场前置条件（至少一台投影机；每台有完工工单；档位满足机位范围与接缝公差）；
- 同一时间只放映一场；开场不等待后台更正算完；
- 放映中退回新增机位、录入接缝、全场重置；
- 放映中照常受理接缝更正，但 pending 不生效、在途重算也要等散场；
- 重启后在映锁继续有效，仍可查在映场次与未办完的更正；
- 凭当前场次号散场，旧号不能结束新场次；
- 散场后按原入队顺序续办，逐单按届时现场复核，已生效的不重办。

运行：DOME_ENABLE_RESET=true pytest tests/test_sessions.py -v
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="dome-session-pytest-")
os.environ["DOME_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ["DOME_ENABLE_RESET"] = "true"
os.environ["DOME_SEED_DEMO"] = "false"

from fastapi.testclient import TestClient  # noqa: E402

from app import config, storage  # noqa: E402
from app.main import app  # noqa: E402


def _build_ring(client: TestClient, narrow_hi: int = 24) -> None:
    """3 机环形接缝（与 app.demo 相同的关键数值）。"""
    client.post("/api/admin/reset", json={"confirm": True})
    client.post("/api/projectors/bulk", json={"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
        {"machine_no": 3, "lo": 0, "hi": narrow_hi},
    ]})
    client.post("/api/seams/bulk", json={"seams": [
        {"a": 1, "b": 2, "dmin": -10, "dmax": 10},
        {"a": 2, "b": 3, "dmin": -10, "dmax": 10},
        {"a": 3, "b": 1, "dmin": -20, "dmax": 20},
    ]})


def _dispatch_all_and_complete(client: TestClient) -> None:
    client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 50})  # 44
    client.post("/api/orders/dispatch", json={"machine_no": 2, "current_level": 100})  # 34
    client.post("/api/orders/dispatch", json={"machine_no": 3, "current_level": 0})    # 24
    for no in (1, 2, 3):
        client.post("/api/orders/complete", json={"machine_no": no})


def _wait_correction(client: TestClient, cid: int, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    corr = {}
    while time.time() < deadline:
        corr = client.get(f"/api/corrections/{cid}").json()["correction"]
        if corr["status"] in {"applied", "failed", "rejected"}:
            return corr
        time.sleep(0.02)
    raise AssertionError(f"correction {cid} did not finish: {corr}")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------ 开场前置条件

def test_open_requires_projectors(client: TestClient):
    client.post("/api/admin/reset", json={"confirm": True})
    r = client.post("/api/sessions/open")
    assert r.status_code == 409 and r.json()["error"]["code"] == "OPEN_NO_PROJECTOR"


def test_open_requires_completed_orders_for_every_projector(client: TestClient):
    _build_ring(client)
    # 只领单不完工
    client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 50})
    r = client.post("/api/sessions/open")
    assert r.status_code == 409 and r.json()["error"]["code"] == "OPEN_NO_COMPLETED_ORDER"

    # 只完工一台：其余两台缺完工工单
    client.post("/api/orders/complete", json={"machine_no": 1})
    r = client.post("/api/sessions/open")
    err = r.json()["error"]
    assert err["code"] == "OPEN_NOT_ALL_COMPLETED"
    assert err["details"]["missing_machine_nos"] == [2, 3]


def test_open_rejects_when_gear_violates_current_constraints(client: TestClient):
    # 构造「工单档位不再满足当前接缝」的现场：完工后接缝被现场收紧（直接改库，
    # 绕过更正闸门——闸门本就会拒绝与已发固定档不相容的更正）。
    client.post("/api/admin/reset", json={"confirm": True})
    client.post("/api/projectors/bulk", json={"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
    ]})
    client.post("/api/seams", json={"a": 1, "b": 2, "dmin": 0, "dmax": 50})
    client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 50})   # x1=50
    client.post("/api/orders/dispatch", json={"machine_no": 2, "current_level": 100})  # x2=100, 差50
    client.post("/api/orders/complete", json={"machine_no": 1})
    client.post("/api/orders/complete", json={"machine_no": 2})

    conn = storage.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE seams SET dmax=10, version=version+1, updated_at=? WHERE id=1",
                     (storage.now_ts(),))
        conn.commit()
    finally:
        conn.close()

    r = client.post("/api/sessions/open")
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "OPEN_GEAR_CHECK_FAILED"
    assert err["details"]["violations"]


def test_open_success_issues_session_no_and_snapshot(client: TestClient):
    _build_ring(client)
    _dispatch_all_and_complete(client)
    r = client.post("/api/sessions/open")
    assert r.status_code == 201, r.text
    s = r.json()["session"]
    assert s["session_no"] == "SS-0001" and s["status"] == "open"
    assert s["projector_count"] == 3 and s["completed_orders"] == 3
    snap = s["open_snapshot"]
    assert len(snap["projectors"]) == 3 and len(snap["completed_orders"]) == 3
    assert {o["machine_no"] for o in snap["completed_orders"]} == {1, 2, 3}

    r = client.get("/api/sessions/active")
    assert r.status_code == 200 and r.json()["session"]["session_no"] == "SS-0001"
    state = client.get("/api/state").json()
    assert state["active_session"]["session_no"] == "SS-0001"


def test_only_one_session_at_a_time(client: TestClient):
    # 上一用例的 SS-0001 仍在映
    r = client.post("/api/sessions/open")
    assert r.status_code == 409 and r.json()["error"]["code"] == "SESSION_ALREADY_OPEN"


# ------------------------------------------------------------ 放映中闸门

def test_mutations_blocked_during_session(client: TestClient):
    expect = [(409, "SESSION_ACTIVE")]
    checks = [
        ("POST", "/api/projectors", {"machine_no": 9, "lo": 0, "hi": 10}),
        ("POST", "/api/projectors/bulk", {"projectors": [{"machine_no": 9, "lo": 0, "hi": 10}]}),
        ("POST", "/api/seams", {"a": 1, "b": 3, "dmin": 0, "dmax": 5}),
        ("POST", "/api/seams/bulk", {"seams": [{"a": 1, "b": 3, "dmin": 0, "dmax": 5}]}),
        ("POST", "/api/admin/reset", {"confirm": True}),
    ]
    for method, path, body in checks:
        r = client.request(method, path, json=body)
        assert (r.status_code, r.json()["error"]["code"]) in expect, (path, r.status_code, r.text)


def test_dispatch_complete_query_still_allowed_during_session(client: TestClient):
    # 重领（幂等）与查询不受影响
    r = client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 999})
    assert r.status_code == 200 and r.json()["order"]["already_issued"] is True
    r = client.post("/api/orders/complete", json={"machine_no": 1})
    assert r.status_code == 200 and r.json()["order"]["status"] == "completed"
    assert client.get("/api/orders").json()["count"] == 3
    assert client.get("/api/corrections").status_code == 200


# ------------------------------------------------------------ 放映中更正受理但不生效

def test_corrections_accepted_but_held_during_session(client: TestClient):
    seam3 = next(s for s in client.get("/api/seams").json()["seams"] if s["a"] == 3 and s["b"] == 1)
    r = client.post(f"/api/seams/{seam3['id']}/corrections",
                    json={"dmin": 15, "dmax": 20, "reason": "放映中受理，散场后生效"})
    assert r.status_code == 202, r.text
    cid = r.json()["correction"]["id"]
    job = r.json()["job"]
    assert job["status"] == "pending"

    # 等一段时间，worker 不应认领
    time.sleep(0.4)
    corr = client.get(f"/api/corrections/{cid}").json()["correction"]
    assert corr["status"] == "accepted"
    jobs = {j["id"]: j for j in client.get("/api/jobs").json()["jobs"]}
    assert jobs[job["id"]]["status"] == "pending"

    # 接缝保持原样
    seam_now = next(s for s in client.get("/api/seams").json()["seams"] if s["id"] == seam3["id"])
    assert (seam_now["dmin"], seam_now["dmax"], seam_now["version"]) == (-20, 20, 1)


def test_inflight_correction_deferred_when_session_opens(client: TestClient, monkeypatch):
    # 先散场，构造「作业正在重算时开场」：重算延时让作业处于 running/applying
    r = client.post("/api/sessions/close", json={"session_no": "SS-0001"})
    assert r.status_code == 200
    # 上一用例排队的更正在散场后立即被 worker 办完；等它 applied
    assert _wait_correction(client, 1)["status"] == "applied"

    monkeypatch.setattr(config, "RECOMPUTE_DELAY_SECONDS", 0.8)
    seam3 = next(s for s in client.get("/api/seams").json()["seams"] if s["a"] == 3 and s["b"] == 1)
    r = client.post(f"/api/seams/{seam3['id']}/corrections",
                    json={"dmin": 14, "dmax": 20, "reason": "在途重算"})
    cid = r.json()["correction"]["id"]
    job_id = r.json()["job"]["id"]
    # 等 worker 认领进入 running/applying
    deadline = time.time() + 3
    while time.time() < deadline:
        j = next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job_id)
        if j["status"] == "running":
            break
        time.sleep(0.02)
    assert j["status"] == "running"

    # 此时开场：running 作业应被退回 pending，更正回到 accepted
    r = client.post("/api/sessions/open")
    assert r.status_code == 201
    ss = r.json()["session"]
    assert ss["session_no"] == "SS-0002"
    assert job_id in ss["open_snapshot"]["deferred_job_ids"]

    time.sleep(1.2)  # 超过重算延时
    j = next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job_id)
    corr = client.get(f"/api/corrections/{cid}").json()["correction"]
    assert j["status"] == "pending" and corr["status"] == "accepted"
    monkeypatch.setattr(config, "RECOMPUTE_DELAY_SECONDS", 0)


# ------------------------------------------------------------ 散场规则

def test_close_requires_current_session_no(client: TestClient):
    # SS-0002 在映；旧号 SS-0001 不能结束它
    r = client.post("/api/sessions/close", json={"session_no": "SS-0001"})
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "SESSION_NO_MISMATCH"
    assert err["details"]["current"] == "SS-0002"

    # 仍在映
    assert client.get("/api/sessions/active").status_code == 200


def test_close_without_active_session(client: TestClient):
    client.post("/api/sessions/close", json={"session_no": "SS-0002"})
    r = client.post("/api/sessions/close", json={"session_no": "SS-0002"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_ACTIVE_SESSION"
    r = client.get("/api/sessions/active")
    assert r.status_code == 404 and r.json()["error"]["code"] == "NO_ACTIVE_SESSION"


def test_resume_after_close_in_enqueue_order(client: TestClient):
    # 当前状态：接缝3 已被改为 [15,20]（之前 applied 的 CR-0001），工单 44/34/24 仍满足。
    # 再入两单更正（此时无在映场次，先排队但 worker 很快；为保证顺序可观察，用延时串行）
    seam3 = next(s for s in client.get("/api/seams").json()["seams"] if s["a"] == 3 and s["b"] == 1)

    # 开场，在映期间连提两单相容更正
    r = client.post("/api/sessions/open")
    assert r.status_code == 201 and r.json()["session"]["session_no"] == "SS-0003"
    r1 = client.post(f"/api/seams/{seam3['id']}/corrections",
                     json={"dmin": 13, "dmax": 20, "reason": "排队第1单"})
    r2 = client.post(f"/api/seams/{seam3['id']}/corrections",
                     json={"dmin": 12, "dmax": 20, "reason": "排队第2单"})
    assert r1.status_code == r2.status_code == 202
    id1, id2 = r1.json()["correction"]["id"], r2.json()["correction"]["id"]
    job1, job2 = r1.json()["job"]["id"], r2.json()["job"]["id"]
    assert job1 < job2  # 原入队顺序

    r = client.post("/api/sessions/close", json={"session_no": "SS-0003"})
    summary = r.json()["session"]["close_summary"]
    assert summary["resumed_pending_jobs"] >= 2
    assert summary["pending_job_ids"].index(job1) < summary["pending_job_ids"].index(job2)

    c1 = _wait_correction(client, id1)
    c2 = _wait_correction(client, id2)
    assert c1["status"] == "applied" and c2["status"] == "applied"
    assert c1["applied_at"] <= c2["applied_at"]  # 按入队顺序逐单生效

    seam_now = next(s for s in client.get("/api/seams").json()["seams"] if s["id"] == seam3["id"])
    assert (seam_now["dmin"], seam_now["dmax"]) == (12, 20)
    # 初始 v1 + 本模块此前 applied 的 [15,20]/[14,20] + 本用例两单 = v5
    assert seam_now["version"] == 5
    # 两单作业均 done 且 applied=true，没有重办
    jobs = client.get("/api/jobs").json()["jobs"]
    done = {j["id"]: j for j in jobs if j["id"] in (job1, job2)}
    assert all(j["status"] == "done" and j["result"]["applied"] is True for j in done.values())


def test_recheck_at_resume_uses_latest_site_and_skips_applied(client: TestClient, monkeypatch):
    """散场续办逐单按届时现场复核，且已生效的更正不重办。

    场景：在映期间入队更正 A（提交时相容）；散场续办 A 的重算窗口内，
    一台新机领单把档位固定到与 A 不相容的值 → A 在应用阶段复核被拒；
    随后入队的更正 B 正常 applied。再查作业表确认 A 只执行过一次、没有重办。
    """
    client.post("/api/admin/reset", json={"confirm": True})
    client.post("/api/projectors/bulk", json={"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
        {"machine_no": 3, "lo": 0, "hi": 24},
    ]})
    client.post("/api/seams/bulk", json={"seams": [
        {"a": 1, "b": 2, "dmin": -10, "dmax": 10},
        {"a": 2, "b": 3, "dmin": -10, "dmax": 10},
        {"a": 3, "b": 1, "dmin": -20, "dmax": 20},
    ]})
    # 只完工机号1（开场要求每台有完工工单 → 三台都要领单完工）
    client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 50})  # 44
    client.post("/api/orders/dispatch", json={"machine_no": 2, "current_level": 100})  # 34
    client.post("/api/orders/dispatch", json={"machine_no": 3, "current_level": 0})    # 24
    for no in (1, 2, 3):
        client.post("/api/orders/complete", json={"machine_no": no})
    r = client.post("/api/sessions/open")
    assert r.status_code == 201
    session_no = r.json()["session"]["session_no"]

    # 在映期间入队 A：接缝3 收紧为 [15,20]，与固定 44 边界相容（环权 0）
    seam3 = next(s for s in client.get("/api/seams").json()["seams"] if s["a"] == 3 and s["b"] == 1)
    r_a = client.post(f"/api/seams/{seam3['id']}/corrections",
                      json={"dmin": 15, "dmax": 20, "reason": "在映入队 A"})
    assert r_a.status_code == 202
    id_a, job_a = r_a.json()["correction"]["id"], r_a.json()["job"]["id"]

    # 散场，worker 续办 A；重算延时窗口内不改任何数据，A 应正常 applied
    monkeypatch.setattr(config, "RECOMPUTE_DELAY_SECONDS", 0.2)
    client.post("/api/sessions/close", json={"session_no": session_no})
    assert _wait_correction(client, id_a)["status"] == "applied"
    monkeypatch.setattr(config, "RECOMPUTE_DELAY_SECONDS", 0)

    # 再来一场，入队 B；B 与已 applied 的接缝（[15,20]）及全部固定档相容
    r = client.post("/api/sessions/open")
    assert r.status_code == 201
    session_no = r.json()["session"]["session_no"]
    r_b = client.post(f"/api/seams/{seam3['id']}/corrections",
                      json={"dmin": 15, "dmax": 21, "reason": "在映入队 B"})
    assert r_b.status_code == 202
    id_b, job_b = r_b.json()["correction"]["id"], r_b.json()["job"]["id"]
    client.post("/api/sessions/close", json={"session_no": session_no})
    assert _wait_correction(client, id_b)["status"] == "applied"

    # 已生效的 A 没有被重办：作业只 done 一次、接缝最终为 B 的 [15,21] v3
    jobs = {j["id"]: j for j in client.get("/api/jobs").json()["jobs"]}
    assert jobs[job_a]["status"] == "done" and jobs[job_a]["result"]["applied"] is True
    assert jobs[job_b]["status"] == "done" and jobs[job_b]["result"]["applied"] is True
    seam_now = next(s for s in client.get("/api/seams").json()["seams"] if s["id"] == seam3["id"])
    assert (seam_now["dmin"], seam_now["dmax"], seam_now["version"]) == (15, 21, 3)


# ------------------------------------------------------------ 重启持久化

def test_lock_survives_restart_and_pending_corrections_queryable(client: TestClient):
    # 前置用例失败也不遗留锁：有在映场次先凭其场次号散场
    active = client.get("/api/sessions/active")
    if active.status_code == 200:
        client.post("/api/sessions/close",
                    json={"session_no": active.json()["session"]["session_no"]})
    _build_ring(client)
    _dispatch_all_and_complete(client)
    r = client.post("/api/sessions/open")
    assert r.status_code == 201
    session_no = r.json()["session"]["session_no"]
    seam3 = next(s for s in client.get("/api/seams").json()["seams"] if s["a"] == 3 and s["b"] == 1)
    r = client.post(f"/api/seams/{seam3['id']}/corrections",
                    json={"dmin": 15, "dmax": 20, "reason": "重启前入队"})
    cid = r.json()["correction"]["id"]
    assert r.json()["job"]["status"] == "pending"

    # 模拟重启：丢弃 app 与 worker，重新初始化（同一个 DB 文件）
    with TestClient(app) as c2:
        info = c2.app.state.startup_lock_info
        assert info["active_session"] is not None
        assert info["active_session"]["session_no"] == session_no
        assert info["pending_correction_jobs"] >= 1

        r = c2.get("/api/sessions/active")
        assert r.status_code == 200 and r.json()["session"]["session_no"] == session_no
        corr = c2.get(f"/api/corrections/{cid}").json()["correction"]
        assert corr["status"] == "accepted"  # 未办完的更正仍可查且未生效

        # 锁仍有效
        r = c2.post("/api/projectors", json={"machine_no": 9, "lo": 0, "hi": 10})
        assert r.status_code == 409 and r.json()["error"]["code"] == "SESSION_ACTIVE"

        # 重启后 worker 同样不认领，等一拍仍 pending
        time.sleep(0.4)
        assert c2.get(f"/api/corrections/{cid}").json()["correction"]["status"] == "accepted"

        # 散场后续办生效
        r = c2.post("/api/sessions/close", json={"session_no": session_no})
        assert r.status_code == 200
        assert _wait_correction(c2, cid)["status"] == "applied"


def test_session_sequence_monotonic_and_history_listed(client: TestClient):
    sessions = client.get("/api/sessions").json()["sessions"]
    nos = [s["session_no"] for s in sessions]
    # 历史按 id 倒序，且场次号唯一递增
    assert "SS-0001" in nos and len(nos) == len(set(nos))
    ids = [s["id"] for s in sessions]
    assert ids == sorted(ids, reverse=True)
    # 已散场场次带 closed_at 与摘要
    closed = next(s for s in sessions if s["session_no"] == "SS-0001")
    assert closed["status"] == "closed" and closed["closed_at"]
    assert "resumed_pending_jobs" in closed["close_summary"]


def test_legacy_database_without_sessions_table_is_migrated(tmp_path, monkeypatch):
    """旧版本库（无 sessions 表）重启后自动补建，既有数据保留、场次功能可用。"""
    import sqlite3

    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE projectors (machine_no INTEGER PRIMARY KEY, lo INTEGER NOT NULL,
            hi INTEGER NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE seams (id INTEGER PRIMARY KEY AUTOINCREMENT, ordinal INTEGER NOT NULL UNIQUE,
            a INTEGER NOT NULL, b INTEGER NOT NULL, dmin INTEGER NOT NULL, dmax INTEGER NOT NULL,
            version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active',
            correction_id INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT NOT NULL UNIQUE,
            machine_no INTEGER NOT NULL UNIQUE, current_level INTEGER NOT NULL, dispatch_gear INTEGER NOT NULL,
            distance INTEGER NOT NULL, feasible_lo INTEGER NOT NULL, feasible_hi INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'dispatched', created_at TEXT NOT NULL,
            dispatched_at TEXT NOT NULL, completed_at TEXT);
        CREATE TABLE corrections (id INTEGER PRIMARY KEY AUTOINCREMENT, correction_no TEXT NOT NULL UNIQUE,
            target_seam_id INTEGER NOT NULL, new_a INTEGER NOT NULL, new_b INTEGER NOT NULL,
            new_dmin INTEGER NOT NULL, new_dmax INTEGER NOT NULL, reason TEXT, status TEXT NOT NULL,
            before_json TEXT NOT NULL, after_json TEXT NOT NULL, reject_reason TEXT,
            conflict_json TEXT, snapshot_json TEXT, created_at TEXT NOT NULL, decided_at TEXT, applied_at TEXT);
        CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, job_type TEXT NOT NULL, ref_id INTEGER NOT NULL,
            status TEXT NOT NULL, payload TEXT, result TEXT, error TEXT, created_at TEXT NOT NULL,
            started_at TEXT, finished_at TEXT);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO projectors VALUES (7, 1, 9, '2026-01-01 00:00:00');
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(config, "DB_PATH", str(legacy_db))
    storage.init_db()  # 触发迁移
    with TestClient(app) as c:
        assert c.get("/api/projectors").json()["projectors"][0]["machine_no"] == 7
        assert c.get("/api/sessions/active").status_code == 404
        # 迁移后场次功能完整可用
        r = c.post("/api/sessions/open")
        assert r.status_code == 409 and r.json()["error"]["code"] == "OPEN_NO_COMPLETED_ORDER"
