"""基于 FastAPI TestClient 的 API 流程测试（顺序执行，覆盖主业务规则）。

并发压力由 scripts/concurrency_check.py 对真实 uvicorn 服务执行。
运行：DOME_ENABLE_RESET=true pytest tests/test_api_flow.py -v
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="dome-pytest-")
os.environ["DOME_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ["DOME_ENABLE_RESET"] = "true"
os.environ["DOME_SEED_DEMO"] = "false"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        c.post("/api/admin/reset", json={"confirm": True})
        yield c


def _wait_correction(client: TestClient, cid: int, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/corrections/{cid}")
        corr = r.json()["correction"]
        if corr["status"] in {"applied", "failed", "rejected"}:
            return corr
        time.sleep(0.05)
    raise AssertionError(f"correction {cid} did not finish: {corr}")


def test_health_and_docs(client: TestClient):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["ok"] is True
    r = client.get("/docs")
    assert r.status_code == 200
    assert "swagger" in r.text.lower() or "FastAPI" in r.text


def test_headline_dispatch_then_rejected_correction(client: TestClient):
    # 场景：3 机环形接缝（与 app.demo 相同的关键数值）
    r = client.post("/api/projectors/bulk", json={"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
        {"machine_no": 3, "lo": 0, "hi": 24},
    ]})
    assert r.status_code == 201, r.text
    r = client.post("/api/seams/bulk", json={"seams": [
        {"a": 1, "b": 2, "dmin": -10, "dmax": 10},
        {"a": 2, "b": 3, "dmin": -10, "dmax": 10},
        {"a": 3, "b": 1, "dmin": -20, "dmax": 20},
    ]})
    assert r.status_code == 201, r.text
    seam3 = next(s for s in client.get("/api/seams").json()["seams"] if s["a"] == 3 and s["b"] == 1)

    # 领单：当前 50 → 最近可行 44
    r = client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 50})
    assert r.status_code == 201, r.text
    order = r.json()["order"]
    assert order["dispatch_gear"] == 44
    assert order["feasible_lo"] == 0 and order["feasible_hi"] == 44
    oid = order["id"]

    # 重领给原单
    r = client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 999})
    assert r.status_code == 200
    again = r.json()["order"]
    assert again["id"] == oid and again["dispatch_gear"] == 44 and again["already_issued"] is True

    # 更正 [15,19] → 409 退回，负环权 -1
    r = client.post(f"/api/seams/{seam3['id']}/corrections",
                    json={"dmin": 15, "dmax": 19, "reason": "pytest reject"})
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "CORRECTION_REJECTED"
    assert err["details"]["conflict"]["cycle_total_weight"] == -1

    # 原接缝、原工单照用
    seam3_now = next(s for s in client.get("/api/seams").json()["seams"] if s["id"] == seam3["id"])
    assert (seam3_now["dmin"], seam3_now["dmax"], seam3_now["version"]) == (-20, 20, 1)
    order_now = client.get(f"/api/orders/{oid}").json()["order"]
    assert order_now["dispatch_gear"] == 44 and order_now["status"] == "dispatched"

    # 退回记录可查
    corr_list = client.get("/api/corrections").json()["corrections"]
    assert any(c["status"] == "rejected" for c in corr_list)


def test_compatible_correction_applies_and_rest_dispatch_forced(client: TestClient):
    seam3 = next(s for s in client.get("/api/seams").json()["seams"] if s["a"] == 3 and s["b"] == 1)
    r = client.post(f"/api/seams/{seam3['id']}/corrections",
                    json={"dmin": 15, "dmax": 20, "reason": "pytest accept"})
    assert r.status_code == 202, r.text
    cid = r.json()["correction"]["id"]
    corr = _wait_correction(client, cid)
    assert corr["status"] == "applied", corr

    seam3_now = next(s for s in client.get("/api/seams").json()["seams"] if s["id"] == seam3["id"])
    assert (seam3_now["dmin"], seam3_now["dmax"], seam3_now["version"]) == (15, 20, 2)

    r = client.post("/api/orders/dispatch", json={"machine_no": 2, "current_level": 100})
    assert r.status_code == 201 and r.json()["order"]["dispatch_gear"] == 34
    r = client.post("/api/orders/dispatch", json={"machine_no": 3, "current_level": 0})
    assert r.status_code == 201 and r.json()["order"]["dispatch_gear"] == 24

    # 任意顺序完工 + 幂等
    assert client.post("/api/orders/complete", json={"machine_no": 3}).json()["order"]["status"] == "completed"
    o1 = client.get("/api/orders/by-machine/1").json()["order"]
    assert client.post(f"/api/orders/{o1['id']}/complete", json={}).json()["order"]["status"] == "completed"
    assert client.post("/api/orders/complete", json={"machine_no": 2}).json()["order"]["status"] == "completed"
    again = client.post("/api/orders/complete", json={"machine_no": 1})
    assert again.status_code == 200 and again.json()["order"]["status"] == "completed"
    orders = client.get("/api/orders").json()["orders"]
    assert all(o["status"] == "completed" for o in orders)


def test_no_solution_dispatch_creates_nothing(client: TestClient):
    client.post("/api/admin/reset", json={"confirm": True})
    client.post("/api/projectors/bulk", json={"projectors": [
        {"machine_no": 1, "lo": 0, "hi": 100},
        {"machine_no": 2, "lo": 0, "hi": 100},
        {"machine_no": 3, "lo": 0, "hi": 100},
    ]})
    client.post("/api/seams/bulk", json={"seams": [
        {"a": 1, "b": 2, "dmin": 0, "dmax": 10},
        {"a": 2, "b": 3, "dmin": 0, "dmax": 10},
        {"a": 3, "b": 1, "dmin": 5, "dmax": 10},
    ]})
    r = client.post("/api/orders/dispatch", json={"machine_no": 1, "current_level": 50})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NO_COMMON_SOLUTION"
    assert client.get("/api/orders").json()["count"] == 0


def test_projector_limit_and_validation(client: TestClient):
    client.post("/api/admin/reset", json={"confirm": True})
    r = client.post("/api/projectors/bulk",
                    json={"projectors": [{"machine_no": i, "lo": 0, "hi": 10} for i in range(1, 33)]})
    assert r.status_code == 201
    r = client.post("/api/projectors", json={"machine_no": 33, "lo": 0, "hi": 10})
    assert r.status_code == 409 and r.json()["error"]["code"] == "PROJECTOR_LIMIT"
    r = client.post("/api/seams", json={"a": 1, "b": 2, "dmin": 5, "dmax": 1})
    assert r.status_code == 422
    r = client.post("/api/seams", json={"a": 1, "b": 99, "dmin": 0, "dmax": 1})
    assert r.status_code == 422
