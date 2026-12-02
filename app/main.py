"""FastAPI 入口：球幕调光发单服务。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build

交互文档：http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import config, storage
from .errors import DomainError
from .schemas import CompleteIn, CorrectionIn, DispatchIn, ProjectorIn, ProjectorsBulkIn, ResetIn, SeamIn, SeamsBulkIn, SessionCloseIn
from .worker import CorrectionWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("dome.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    storage.init_db()
    seeded = False
    if config.SEED_DEMO:
        seeded = storage.seed_demo_if_empty()
    worker = CorrectionWorker()
    worker.start()
    app.state.worker = worker
    app.state.seeded_demo = seeded
    lock_info = storage.startup_lock_info()
    app.state.startup_lock_info = lock_info
    if lock_info["active_session"] is not None:
        log.info(
            "restart: lock still effective, active session=%s, pending correction jobs=%s",
            lock_info["active_session"]["session_no"], lock_info["pending_correction_jobs"],
        )
    log.info(
        "%s v%s ready | db=%s reset=%s seed=%s recompute_delay=%.2fs",
        config.APP_NAME, config.APP_VERSION, config.DB_PATH,
        config.ENABLE_RESET, config.SEED_DEMO, config.RECOMPUTE_DELAY_SECONDS,
    )
    yield
    worker.stop()


app = FastAPI(
    title=config.APP_NAME,
    version=config.APP_VERSION,
    description=(
        "球幕放映前各机位技师就地领单调光的发单服务。\n\n"
        "- 录入至多 32 台投影机的整数可调档位范围；\n"
        "- 按顺序录入接缝（两台机号 + 第二台减第一台的允许档位差闭区间）；\n"
        "- 领单时上报机号与当前档位，系统只保留发单时仍使全场有共同解的档位，"
        "取离当前最近者；无解则提示且不发单；\n"
        "- 已发档位固定，重领返回原单；报完工不分先后、可重复；\n"
        "- 接缝更正先过「已发档位相容闸门」，不相容即退回（原接缝/工单照用），"
        "相容则入队后台重算应用；领单与完工不等待更正算完。\n"
        "- 开场/散场：值班员开场须场内至少一台投影机、每台均有完工工单且工单档位"
        "满足当前机位范围与接缝公差，满足才发场次号，同一时间只放映一场；放映中"
        "退回新增机位、录入接缝与全场重置，更正照常受理但一律到散场后才生效；"
        "重启后在映锁继续有效；凭当前场次号散场后，更正按原入队顺序逐单复核续办。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(DomainError)
async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


# ---------------------------------------------------------------- 元信息

@app.get("/", tags=["meta"], summary="服务信息")
def root() -> dict[str, Any]:
    return {
        "ok": True,
        "service": config.APP_NAME,
        "version": config.APP_VERSION,
        "docs": "/docs",
        "health": "/api/health",
        "max_projectors": config.MAX_PROJECTORS,
        "demo_seeded": getattr(app.state, "seeded_demo", False),
    }


@app.get("/api/health", tags=["meta"], summary="健康检查")
def health() -> dict[str, Any]:
    db_ok = storage.ping()
    return {"ok": db_ok, "status": "ok" if db_ok else "degraded", "db": config.DB_PATH}


@app.get("/api/state", tags=["query"], summary="全场快照：投影机/接缝/工单/更正/作业")
def state() -> dict[str, Any]:
    return {"ok": True, **storage.state_snapshot()}


# ---------------------------------------------------------------- 管理

@app.post("/api/admin/reset", tags=["admin"], summary="清空全场数据（仅 DOME_ENABLE_RESET=true 时可用）")
def admin_reset(body: ResetIn) -> dict[str, Any]:
    if not config.ENABLE_RESET:
        raise DomainError(
            403, "RESET_DISABLED",
            "重置接口未启用：请设置环境变量 DOME_ENABLE_RESET=true 后重启服务",
        )
    if not body.confirm:
        raise DomainError(400, "CONFIRM_REQUIRED", "请在请求体中传 {\"confirm\": true} 以确认清空")
    storage.reset_all()
    return {"ok": True, "message": "全场数据已清空（投影机、接缝、工单、更正、作业、场次）"}


# ---------------------------------------------------------------- 场次：开场 / 散场

@app.post("/api/sessions/open", tags=["sessions"], status_code=201,
          summary="值班员开场：条件满足才发场次号（同一时间只放映一场）")
def open_session() -> dict[str, Any]:
    session = storage.open_session()
    return {
        "ok": True,
        "message": (
            f"开场成功：场次号 {session['session_no']}（{session['projector_count']} 台投影机、"
            f"{session['completed_orders']} 张完工工单均已核对）"
        ),
        "session": session,
    }


@app.post("/api/sessions/close", tags=["sessions"], summary="凭当前场次号散场（旧号不能结束新场次）")
def close_session(body: SessionCloseIn) -> dict[str, Any]:
    session = storage.close_session(body.session_no)
    resumed = (session["close_summary"] or {}).get("resumed_pending_jobs", 0)
    return {
        "ok": True,
        "message": f"场次 {session['session_no']} 已散场；{resumed} 单更正按原入队顺序续办（逐单按届时现场复核）",
        "session": session,
    }


@app.get("/api/sessions/active", tags=["sessions"], summary="查询当前在映场次（无则 404）")
def get_active_session() -> dict[str, Any]:
    session = storage.get_active_session()
    if session is None:
        raise DomainError(404, "NO_ACTIVE_SESSION", "当前没有在映场次")
    return {"ok": True, "session": session}


@app.get("/api/sessions", tags=["sessions"], summary="列出历史场次（最近在前）")
def list_sessions() -> dict[str, Any]:
    sessions = storage.list_sessions()
    return {"ok": True, "count": len(sessions), "sessions": sessions}


@app.get("/api/sessions/{session_id}", tags=["sessions"], summary="查询单场（含开场快照与散场续办摘要）")
def get_session(session_id: int) -> dict[str, Any]:
    return {"ok": True, "session": storage.get_session(session_id)}


# ---------------------------------------------------------------- 投影机

@app.post("/api/projectors/bulk", tags=["projectors"], status_code=201,
           summary="批量录入投影机档位范围（至多 32 台）")
def create_projectors_bulk(body: ProjectorsBulkIn) -> dict[str, Any]:
    items = [p.model_dump() for p in body.projectors]
    created = storage.add_projectors(items)
    return {"ok": True, "created": len(created), "projectors": created}


@app.post("/api/projectors", tags=["projectors"], status_code=201, summary="录入单台投影机档位范围")
def create_projector(body: ProjectorIn) -> dict[str, Any]:
    created = storage.add_projectors([body.model_dump()])
    return {"ok": True, "projector": created[0]}


@app.get("/api/projectors", tags=["projectors"], summary="列出全部投影机")
def list_projectors() -> dict[str, Any]:
    return {"ok": True, "count": len(storage.list_projectors()), "projectors": storage.list_projectors()}


# ---------------------------------------------------------------- 接缝

@app.post("/api/seams/bulk", tags=["seams"], status_code=201, summary="按顺序批量录入接缝")
def create_seams_bulk(body: SeamsBulkIn) -> dict[str, Any]:
    items = [s.model_dump() for s in body.seams]
    created = storage.add_seams(items)
    return {"ok": True, "created": len(created), "seams": created}


@app.post("/api/seams", tags=["seams"], status_code=201, summary="录入一条接缝")
def create_seam(body: SeamIn) -> dict[str, Any]:
    created = storage.add_seams([body.model_dump()])
    return {"ok": True, "seam": created[0]}


@app.get("/api/seams", tags=["seams"], summary="列出当前生效接缝（按录入顺序）")
def list_seams() -> dict[str, Any]:
    seams = storage.list_seams(active_only=True)
    return {"ok": True, "count": len(seams), "seams": seams}


@app.get("/api/seams/{seam_id}", tags=["seams"], summary="查询单条接缝")
def get_seam(seam_id: int) -> dict[str, Any]:
    return {"ok": True, "seam": storage.get_seam(seam_id)}


# ---------------------------------------------------------------- 工单 / 领单 / 完工

@app.post("/api/orders/dispatch", tags=["orders"], summary="领单：报机号与当前档位，返回最近可行固定档")
def dispatch(body: DispatchIn) -> JSONResponse:
    order = storage.dispatch_order(body.machine_no, body.current_level)
    status_code = 200 if order["already_issued"] else 201
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": True,
            "message": "重领，返回原单（已发档位固定）" if order["already_issued"]
            else f"发单成功：机号{order['machine_no']} 固定档位 {order['dispatch_gear']}",
            "order": order,
        },
    )


@app.post("/api/orders/complete", tags=["orders"], summary="报完工（按机号，不分先后、幂等）")
def complete_by_machine(body: CompleteIn) -> dict[str, Any]:
    if body.machine_no is None:
        raise DomainError(422, "BAD_REQUEST", "按机号报完工需要提供 machine_no（或改用 /api/orders/{id}/complete）")
    order = storage.complete_order(machine_no=body.machine_no)
    return {"ok": True, "message": f"机号{order['machine_no']} 工单 {order['order_no']} 已完工", "order": order}


@app.post("/api/orders/{order_id}/complete", tags=["orders"], summary="按工单 ID 报完工（不分先后、幂等）")
def complete_by_id(order_id: int, body: CompleteIn | None = None) -> dict[str, Any]:
    order = storage.complete_order(order_id=order_id)
    return {"ok": True, "message": f"工单 {order['order_no']} 已完工", "order": order}


@app.get("/api/orders", tags=["orders"], summary="列出全部工单")
def list_orders() -> dict[str, Any]:
    orders = storage.list_orders()
    return {"ok": True, "count": len(orders), "orders": orders}


@app.get("/api/orders/{order_id}", tags=["orders"], summary="查询工单")
def get_order(order_id: int) -> dict[str, Any]:
    return {"ok": True, "order": storage.get_order(order_id)}


@app.get("/api/orders/by-machine/{machine_no}", tags=["orders"], summary="按机号查询工单（无单返回 404）")
def get_order_by_machine(machine_no: int) -> dict[str, Any]:
    return {"ok": True, "order": storage.get_order_by_machine(machine_no)}


# ---------------------------------------------------------------- 接缝更正

@app.post("/api/seams/{seam_id}/corrections", tags=["corrections"],
          summary="提交接缝更正：不相容即 409 退回；相容则 202 入队异步应用")
def submit_correction(seam_id: int, body: CorrectionIn) -> JSONResponse:
    result = storage.submit_correction(
        target_seam_id=seam_id,
        new_dmin=body.dmin,
        new_dmax=body.dmax,
        new_a=body.a,
        new_b=body.b,
        reason=body.reason,
    )
    corr = result["correction"]
    return JSONResponse(
        status_code=202,
        content={
            "ok": True,
            "message": f"更正 {corr['correction_no']} 通过相容闸门，已入队后台重算应用",
            "correction": corr,
            "job": result["job"],
            "follow": f"GET /api/corrections/{corr['id']} 查看 applying/applied 状态",
        },
    )


@app.get("/api/corrections", tags=["corrections"], summary="列出全部更正单")
def list_corrections() -> dict[str, Any]:
    corrections = storage.list_corrections()
    return {"ok": True, "count": len(corrections), "corrections": corrections}


@app.get("/api/corrections/{correction_id}", tags=["corrections"], summary="查询更正单状态（rejected/applied/...）")
def get_correction(correction_id: int) -> dict[str, Any]:
    return {"ok": True, "correction": storage.get_correction(correction_id)}


@app.get("/api/jobs", tags=["corrections"], summary="列出后台作业")
def list_jobs() -> dict[str, Any]:
    return {"ok": True, "jobs": storage.list_jobs()}
