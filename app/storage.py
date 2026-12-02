"""SQLite 持久层与事务性业务操作。

并发模型：
- 每个请求/工作线程使用独立连接，WAL 模式 + busy_timeout；
- 所有「读状态 → 求解 → 写结果」的关键区都以 `BEGIN IMMEDIATE`
  打开写事务，SQLite 写锁在此刻串行化，因此并发领单不会出现
  两个请求基于同一快照各自发单的问题；
- orders.machine_no 上有 UNIQUE 约束作为最后防线，重复领单返回原单。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import config, demo
from .errors import CorrectionRejected, DomainError
from .solver import Projector, Seam, nearest_choice, conflict_report, solve_assignment, verify_assignment

log = logging.getLogger("dome.storage")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projectors (
    machine_no INTEGER PRIMARY KEY,
    lo         INTEGER NOT NULL,
    hi         INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seams (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ordinal     INTEGER NOT NULL UNIQUE,
    a           INTEGER NOT NULL,
    b           INTEGER NOT NULL,
    dmin        INTEGER NOT NULL,
    dmax        INTEGER NOT NULL,
    version     INTEGER NOT NULL DEFAULT 1,
    status      TEXT NOT NULL DEFAULT 'active',
    correction_id INTEGER,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no        TEXT NOT NULL UNIQUE,
    machine_no      INTEGER NOT NULL UNIQUE,
    current_level   INTEGER NOT NULL,
    dispatch_gear   INTEGER NOT NULL,
    distance        INTEGER NOT NULL,
    feasible_lo     INTEGER NOT NULL,
    feasible_hi     INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'dispatched',
    created_at      TEXT NOT NULL,
    dispatched_at   TEXT NOT NULL,
    completed_at    TEXT
);

CREATE TABLE IF NOT EXISTS corrections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_no   TEXT NOT NULL UNIQUE,
    target_seam_id INTEGER NOT NULL,
    new_a           INTEGER NOT NULL,
    new_b           INTEGER NOT NULL,
    new_dmin        INTEGER NOT NULL,
    new_dmax        INTEGER NOT NULL,
    reason          TEXT,
    status          TEXT NOT NULL,  -- rejected | accepted | applying | applied | failed
    before_json     TEXT NOT NULL,
    after_json      TEXT NOT NULL,
    reject_reason   TEXT,
    conflict_json   TEXT,
    snapshot_json   TEXT,
    created_at      TEXT NOT NULL,
    decided_at      TEXT,
    applied_at      TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type    TEXT NOT NULL,
    ref_id      INTEGER NOT NULL,
    status      TEXT NOT NULL,  -- pending | running | done | error
    payload     TEXT,
    result      TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL,
    started_at  TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    session_no       TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL,  -- open | closed
    opened_at        TEXT NOT NULL,
    closed_at        TEXT,
    projector_count  INTEGER NOT NULL,
    completed_orders INTEGER NOT NULL,
    open_snapshot    TEXT NOT NULL,
    close_summary    TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def connect() -> sqlite3.Connection:
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=config.BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={config.BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # 先收敛可能残留的旧 WAL：旧版本进程崩溃/被强杀后，-wal 中可能带着
        # 迁移前的页，若直接建新表，WAL 回放会把新表覆盖掉。
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    log.info("database initialized at %s", config.DB_PATH)


def _migrate(conn: sqlite3.Connection) -> None:
    """对旧版本库做前向兼容：补齐缺失表（CREATE TABLE IF NOT EXISTS 只建新库）。

    既有表的结构从未变更，新增能力均以新表承载，因此迁移只需补建缺失表。
    """
    existing = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    if "sessions" not in existing:
        conn.execute(
            """
            CREATE TABLE sessions (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                session_no       TEXT NOT NULL UNIQUE,
                status           TEXT NOT NULL,
                opened_at        TEXT NOT NULL,
                closed_at        TEXT,
                projector_count  INTEGER NOT NULL,
                completed_orders INTEGER NOT NULL,
                open_snapshot    TEXT NOT NULL,
                close_summary    TEXT
            )
            """
        )
        log.info("migration: sessions table created on pre-existing database")


# ---------------------------------------------------------------- 读取辅助

def load_projectors(conn: sqlite3.Connection) -> dict[int, Projector]:
    rows = conn.execute("SELECT machine_no, lo, hi FROM projectors ORDER BY machine_no").fetchall()
    return {r["machine_no"]: Projector(r["machine_no"], r["lo"], r["hi"]) for r in rows}


def load_active_seams(conn: sqlite3.Connection) -> list[Seam]:
    rows = conn.execute(
        "SELECT id, ordinal, a, b, dmin, dmax, version FROM seams "
        "WHERE status='active' ORDER BY ordinal, id"
    ).fetchall()
    return [
        Seam(
            id=r["id"],
            ordinal=r["ordinal"],
            a=r["a"],
            b=r["b"],
            dmin=r["dmin"],
            dmax=r["dmax"],
            version=r["version"],
        )
        for r in rows
    ]


def load_fixed_gears(conn: sqlite3.Connection) -> dict[int, int]:
    rows = conn.execute("SELECT machine_no, dispatch_gear FROM orders").fetchall()
    return {r["machine_no"]: int(r["dispatch_gear"]) for r in rows}


def projector_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "machine_no": r["machine_no"],
        "lo": r["lo"],
        "hi": r["hi"],
        "created_at": r["created_at"],
    }


def seam_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "ordinal": r["ordinal"],
        "a": r["a"],
        "b": r["b"],
        "dmin": r["dmin"],
        "dmax": r["dmax"],
        "version": r["version"],
        "status": r["status"],
        "correction_id": r["correction_id"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def order_out(r: sqlite3.Row, already_issued: bool = False) -> dict[str, Any]:
    return {
        "id": r["id"],
        "order_no": r["order_no"],
        "machine_no": r["machine_no"],
        "current_level": r["current_level"],
        "dispatch_gear": r["dispatch_gear"],
        "distance": r["distance"],
        "feasible_lo": r["feasible_lo"],
        "feasible_hi": r["feasible_hi"],
        "status": r["status"],
        "already_issued": already_issued,
        "created_at": r["created_at"],
        "dispatched_at": r["dispatched_at"],
        "completed_at": r["completed_at"],
    }


def correction_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "correction_no": r["correction_no"],
        "target_seam_id": r["target_seam_id"],
        "new_a": r["new_a"],
        "new_b": r["new_b"],
        "new_dmin": r["new_dmin"],
        "new_dmax": r["new_dmax"],
        "reason": r["reason"],
        "status": r["status"],
        "before": json.loads(r["before_json"]),
        "after": json.loads(r["after_json"]),
        "reject_reason": r["reject_reason"],
        "conflict": json.loads(r["conflict_json"]) if r["conflict_json"] else None,
        "snapshot": json.loads(r["snapshot_json"]) if r["snapshot_json"] else None,
        "created_at": r["created_at"],
        "decided_at": r["decided_at"],
        "applied_at": r["applied_at"],
    }


def job_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "job_type": r["job_type"],
        "ref_id": r["ref_id"],
        "status": r["status"],
        "payload": json.loads(r["payload"]) if r["payload"] else None,
        "result": json.loads(r["result"]) if r["result"] else None,
        "error": r["error"],
        "created_at": r["created_at"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
    }


def session_out(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "session_no": r["session_no"],
        "status": r["status"],
        "opened_at": r["opened_at"],
        "closed_at": r["closed_at"],
        "projector_count": r["projector_count"],
        "completed_orders": r["completed_orders"],
        "open_snapshot": json.loads(r["open_snapshot"]),
        "close_summary": json.loads(r["close_summary"]) if r["close_summary"] else None,
    }


def get_active_session_row(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    """在映场次行；无在映场次返回 None。"""
    return conn.execute("SELECT * FROM sessions WHERE status='open' ORDER BY id DESC LIMIT 1").fetchone()


def require_no_active_session(conn: sqlite3.Connection, action: str) -> None:
    """变更类操作的在映闸门：放映中只放行领单/完工/更正/查询。"""
    row = get_active_session_row(conn)
    if row is not None:
        raise DomainError(
            409,
            "SESSION_ACTIVE",
            f"场次 {row['session_no']} 正在放映：{action}须待散场后办理。",
            details={"session_no": row["session_no"], "session_id": row["id"], "action": action},
        )


def _next_seq(conn: sqlite3.Connection, key: str) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    seq = int(row["value"]) + 1 if row else 1
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(seq)),
    )
    return seq


# ---------------------------------------------------------------- 录入

def add_projectors(items: list[dict[str, int]]) -> list[dict[str, Any]]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        require_no_active_session(conn, "新增机位")
        existing = {r["machine_no"] for r in conn.execute("SELECT machine_no FROM projectors").fetchall()}
        total = len(existing)
        seen_batch: set[int] = set()
        ts = now_ts()
        for it in items:
            no = int(it["machine_no"])
            lo, hi = int(it["lo"]), int(it["hi"])
            if lo > hi:
                raise DomainError(422, "INVALID_RANGE", f"机号{no} 档位范围非法：lo={lo} > hi={hi}")
            if no in existing or no in seen_batch:
                raise DomainError(409, "PROJECTOR_DUPLICATE", f"机号 {no} 已存在，不能重复录入")
            seen_batch.add(no)
            total += 1
            if total > config.MAX_PROJECTORS:
                raise DomainError(
                    409,
                    "PROJECTOR_LIMIT",
                    f"投影机最多录入 {config.MAX_PROJECTORS} 台，当前将达到 {total} 台",
                )
            conn.execute(
                "INSERT INTO projectors(machine_no, lo, hi, created_at) VALUES(?,?,?,?)",
                (no, lo, hi, ts),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return list_projectors()


def add_seams(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        require_no_active_session(conn, "录入接缝")
        pnos = {r["machine_no"] for r in conn.execute("SELECT machine_no FROM projectors").fetchall()}
        if not pnos:
            raise DomainError(409, "NO_PROJECTORS", "尚未录入任何投影机，请先录入投影机档位范围")
        max_ord = conn.execute("SELECT COALESCE(MAX(ordinal),0) AS m FROM seams").fetchone()["m"]
        ts = now_ts()
        created: list[int] = []
        for it in items:
            a, b = int(it["a"]), int(it["b"])
            dmin, dmax = int(it["dmin"]), int(it["dmax"])
            if dmin > dmax:
                raise DomainError(422, "INVALID_INTERVAL", f"接缝 {a}→{b} 差值区间非法：dmin={dmin} > dmax={dmax}")
            if a == b:
                raise DomainError(422, "INVALID_SEAM", f"接缝两端必须是两台不同机号，收到 {a}→{b}")
            if a not in pnos or b not in pnos:
                raise DomainError(
                    422,
                    "UNKNOWN_MACHINE",
                    f"接缝引用了未录入的机号：{a if a not in pnos else b}",
                )
            max_ord += 1
            cur = conn.execute(
                "INSERT INTO seams(ordinal, a, b, dmin, dmax, version, status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,1,'active',?,?)",
                (max_ord, a, b, dmin, dmax, ts, ts),
            )
            created.append(int(cur.lastrowid))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return [get_seam(sid) for sid in created]


# ---------------------------------------------------------------- 查询

def list_projectors() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM projectors ORDER BY machine_no").fetchall()
        return [projector_out(r) for r in rows]
    finally:
        conn.close()


def list_seams(active_only: bool = True) -> list[dict[str, Any]]:
    conn = connect()
    try:
        sql = "SELECT * FROM seams"
        if active_only:
            sql += " WHERE status='active'"
        sql += " ORDER BY ordinal, id"
        return [seam_out(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def get_seam(seam_id: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM seams WHERE id=?", (seam_id,)).fetchone()
        if r is None:
            raise DomainError(404, "SEAM_NOT_FOUND", f"接缝 #{seam_id} 不存在")
        return seam_out(r)
    finally:
        conn.close()


def list_orders() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM orders ORDER BY id").fetchall()
        return [order_out(r) for r in rows]
    finally:
        conn.close()


def get_order(order_id: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if r is None:
            raise DomainError(404, "ORDER_NOT_FOUND", f"工单 #{order_id} 不存在")
        return order_out(r)
    finally:
        conn.close()


def get_order_by_machine(machine_no: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM orders WHERE machine_no=?", (machine_no,)).fetchone()
        if r is None:
            raise DomainError(404, "ORDER_NOT_FOUND", f"机号 {machine_no} 尚未领单")
        return order_out(r)
    finally:
        conn.close()


def list_corrections() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM corrections ORDER BY id DESC").fetchall()
        return [correction_out(r) for r in rows]
    finally:
        conn.close()


def get_correction(correction_id: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM corrections WHERE id=?", (correction_id,)).fetchone()
        if r is None:
            raise DomainError(404, "CORRECTION_NOT_FOUND", f"更正单 #{correction_id} 不存在")
        return correction_out(r)
    finally:
        conn.close()


def list_jobs() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 100").fetchall()
        return [job_out(r) for r in rows]
    finally:
        conn.close()


def state_snapshot() -> dict[str, Any]:
    conn = connect()
    try:
        return {
            "projectors": [projector_out(r) for r in conn.execute("SELECT * FROM projectors ORDER BY machine_no").fetchall()],
            "seams": [seam_out(r) for r in conn.execute("SELECT * FROM seams WHERE status='active' ORDER BY ordinal, id").fetchall()],
            "orders": [order_out(r) for r in conn.execute("SELECT * FROM orders ORDER BY id").fetchall()],
            "corrections": [correction_out(r) for r in conn.execute("SELECT * FROM corrections ORDER BY id DESC").fetchall()[:50]],
            "jobs": [job_out(r) for r in conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 50").fetchall()],
            "active_session": session_out(r) if (r := get_active_session_row(conn)) is not None else None,
            "sessions": [session_out(r) for r in conn.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 20").fetchall()],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- 领单 / 完工

def dispatch_order(machine_no: int, current_level: int) -> dict[str, Any]:
    """领单（按机号幂等）。

    关键区在一个 IMMEDIATE 写事务内完成：读取最新档位/接缝/已发档位 →
    求解最近可行档 → 插入工单。并发同机号请求由 UNIQUE 约束与
    「先查原单」保证重领返回原单。
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")

        p_row = conn.execute("SELECT * FROM projectors WHERE machine_no=?", (machine_no,)).fetchone()
        if p_row is None:
            raise DomainError(404, "PROJECTOR_NOT_FOUND", f"机号 {machine_no} 未录入，不能领单")

        existing = conn.execute("SELECT * FROM orders WHERE machine_no=?", (machine_no,)).fetchone()
        if existing is not None:
            # 已发档位固定：重领一律给原单，不重新求解、不改档位。
            conn.commit()
            return order_out(existing, already_issued=True)

        projectors = load_projectors(conn)
        seams = load_active_seams(conn)
        fixed = load_fixed_gears(conn)

        if not seams:
            raise DomainError(409, "NO_SEAMS", "尚未录入任何接缝，无法判定全场共同解，暂不发单")

        choice = nearest_choice(machine_no, int(current_level), projectors, seams, fixed)
        if choice is None:
            report = conflict_report(projectors, seams, fixed) or {}
            conn.rollback()
            raise DomainError(
                409,
                "NO_COMMON_SOLUTION",
                f"机号{machine_no} 领单失败：按发单时的接缝与已发档位，全场不存在共同整数解，暂不发单。",
                details={"machine_no": machine_no, "current_level": current_level, "conflict": report},
            )

        seq = _next_seq(conn, "order_seq")
        order_no = f"WO-{seq:04d}"
        ts = now_ts()
        cur = conn.execute(
            "INSERT INTO orders(order_no, machine_no, current_level, dispatch_gear, distance, "
            "feasible_lo, feasible_hi, status, created_at, dispatched_at) "
            "VALUES(?,?,?,?,?,?,?,'dispatched',?,?)",
            (
                order_no,
                machine_no,
                int(current_level),
                choice.gear,
                choice.distance,
                choice.lo,
                choice.hi,
                ts,
                ts,
            ),
        )
        order_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        conn.commit()
        log.info(
            "dispatch %s machine=%s current=%s gear=%s interval=[%s,%s] dist=%s",
            order_no, machine_no, current_level, choice.gear, choice.lo, choice.hi, choice.distance,
        )
        return order_out(row, already_issued=False)
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except sqlite3.IntegrityError:
        # 并发下唯一约束兜底：另一请求已为本机号发单 → 返回原单。
        conn.rollback()
        row = get_order_by_machine(machine_no)
        row["already_issued"] = True
        return row
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def complete_order(order_id: Optional[int] = None, machine_no: Optional[int] = None) -> dict[str, Any]:
    if order_id is None and machine_no is None:
        raise DomainError(422, "BAD_REQUEST", "必须提供 order_id 或 machine_no")
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if order_id is not None:
            row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            ident = f"工单 #{order_id}"
        else:
            row = conn.execute("SELECT * FROM orders WHERE machine_no=?", (machine_no,)).fetchone()
            ident = f"机号 {machine_no} 的工单"
        if row is None:
            raise DomainError(404, "ORDER_NOT_FOUND", f"{ident} 不存在，无法报完工")
        if row["status"] != "completed":
            ts = now_ts()
            conn.execute("UPDATE orders SET status='completed', completed_at=? WHERE id=?", (ts, row["id"]))
            row = conn.execute("SELECT * FROM orders WHERE id=?", (row["id"],)).fetchone()
        conn.commit()
        return order_out(row)
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 场次：开场 / 散场 / 查询

def _check_opening_conditions(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[int, int]]:
    """开场条件核对：至少一台投影机；每台都有完工工单；工单档位满足机位范围与接缝公差。

    返回 (投影机列表, 完工工单列表, 完工固定档)；条件不满足抛 DomainError。
    """
    projector_rows = conn.execute("SELECT * FROM projectors ORDER BY machine_no").fetchall()
    if not projector_rows:
        raise DomainError(409, "OPEN_NO_PROJECTOR", "开场条件不满足：场内至少要有一台投影机")

    completed_rows = conn.execute(
        "SELECT * FROM orders WHERE status='completed' ORDER BY machine_no"
    ).fetchall()
    if not completed_rows:
        raise DomainError(
            409, "OPEN_NO_COMPLETED_ORDER",
            "开场条件不满足：每台投影机都要有已完工工单，当前没有任何完工工单",
        )

    completed_machines = {r["machine_no"] for r in completed_rows}
    missing = sorted({r["machine_no"] for r in projector_rows} - completed_machines)
    if missing:
        raise DomainError(
            409, "OPEN_NOT_ALL_COMPLETED",
            f"开场条件不满足：{len(missing)} 台投影机尚无完工工单，须每台都已完工才能开场",
            details={"missing_machine_nos": missing},
        )

    projectors = load_projectors(conn)
    seams = load_active_seams(conn)
    assignment = {r["machine_no"]: int(r["dispatch_gear"]) for r in completed_rows}

    # 「工单档位须满足当前的机位范围和接缝公差」：逐条范围 + 逐条接缝差值复核。
    violations = verify_assignment(assignment, projectors, seams)
    conflict = conflict_report(projectors, seams, assignment)
    if conflict is not None and not violations:
        violations.append(conflict["message"])
    if violations:
        raise DomainError(
            409, "OPEN_GEAR_CHECK_FAILED",
            "开场条件不满足：完工工单档位与当前机位范围/接缝公差不一致，核对未通过",
            details={"violations": violations, "conflict": conflict},
        )
    return [projector_out(r) for r in projector_rows], [order_out(r) for r in completed_rows], assignment


def open_session() -> dict[str, Any]:
    """值班员开场：条件全部满足才发场次号；同一时间只放映一场。

    开场不等待任何后台更正算完；若恰有更正作业在重算（running/applying），
    在同一事务内退回 pending/accepted，放映期间一律不生效，散场后按原序续办。
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        active = get_active_session_row(conn)
        if active is not None:
            raise DomainError(
                409, "SESSION_ALREADY_OPEN",
                f"场次 {active['session_no']} 正在放映：同一时间只放映一场，请先凭当前场次号散场",
                details={"session_no": active["session_no"]},
            )

        projectors, completed, _assignment = _check_opening_conditions(conn)

        # 已在重算中的作业退回队列：放映中不生效，散场后按届时现场重新复核。
        deferred_jobs = conn.execute(
            "SELECT id, ref_id FROM jobs WHERE status='running' AND job_type='correction_apply'"
        ).fetchall()
        if deferred_jobs:
            conn.execute(
                "UPDATE jobs SET status='pending', started_at=NULL "
                "WHERE status='running' AND job_type='correction_apply'"
            )
            conn.execute("UPDATE corrections SET status='accepted' WHERE status='applying'")
            log.info("open session: %d in-flight correction job(s) deferred to pending", len(deferred_jobs))

        seq = _next_seq(conn, "session_seq")
        session_no = f"SS-{seq:04d}"
        ts = now_ts()
        snapshot = {
            "projectors": projectors,
            "completed_orders": [
                {"order_no": o["order_no"], "machine_no": o["machine_no"], "dispatch_gear": o["dispatch_gear"]}
                for o in completed
            ],
            "seams": [seam_out(r) for r in conn.execute(
                "SELECT * FROM seams WHERE status='active' ORDER BY ordinal, id").fetchall()],
            "deferred_job_ids": [int(r["id"]) for r in deferred_jobs],
        }
        cur = conn.execute(
            "INSERT INTO sessions(session_no, status, opened_at, projector_count, completed_orders, open_snapshot) "
            "VALUES(?, 'open', ?, ?, ?, ?)",
            (session_no, ts, len(projectors), len(completed), json.dumps(snapshot, ensure_ascii=False)),
        )
        sid = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        conn.commit()
        log.info("session %s opened with %d projectors, %d completed orders",
                 session_no, len(projectors), len(completed))
        return session_out(row)
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def close_session(session_no: str) -> dict[str, Any]:
    """凭当前场次号散场；旧场次号不能结束新场次。

    散场只解除在映锁并记录队列摘要；pending 更正作业由 worker 按原入队顺序
    （jobs.id 升序）自动续办，逐单按届时现场最新数据复核。
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        active = get_active_session_row(conn)
        if active is None:
            raise DomainError(409, "NO_ACTIVE_SESSION", "当前没有在映场次，无需散场")
        if active["session_no"] != session_no:
            raise DomainError(
                409, "SESSION_NO_MISMATCH",
                f"场次号 {session_no} 不是当前在映场次（当前为 {active['session_no']}），旧号不能结束新场次",
                details={"provided": session_no, "current": active["session_no"]},
            )

        pending_jobs = conn.execute(
            "SELECT id, ref_id FROM jobs WHERE status='pending' AND job_type='correction_apply' ORDER BY id"
        ).fetchall()
        pending_corr = conn.execute(
            "SELECT id, correction_no, target_seam_id FROM corrections "
            "WHERE id IN (SELECT ref_id FROM jobs WHERE status='pending' AND job_type='correction_apply') "
            "ORDER BY id"
        ).fetchall()
        ts = now_ts()
        summary = {
            "resumed_pending_jobs": len(pending_jobs),
            "pending_job_ids": [int(r["id"]) for r in pending_jobs],
            "pending_corrections": [
                {"id": int(r["id"]), "correction_no": r["correction_no"], "target_seam_id": int(r["target_seam_id"])}
                for r in pending_corr
            ],
        }
        conn.execute(
            "UPDATE sessions SET status='closed', closed_at=?, close_summary=? WHERE id=?",
            (ts, json.dumps(summary, ensure_ascii=False), active["id"]),
        )
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (active["id"],)).fetchone()
        conn.commit()
        log.info("session %s closed; %d correction job(s) resume in queue order",
                 session_no, len(pending_jobs))
        return session_out(row)
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_active_session() -> Optional[dict[str, Any]]:
    conn = connect()
    try:
        row = get_active_session_row(conn)
        return session_out(row) if row is not None else None
    finally:
        conn.close()


def get_session(session_id: int) -> dict[str, Any]:
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if r is None:
            raise DomainError(404, "SESSION_NOT_FOUND", f"场次 #{session_id} 不存在")
        return session_out(r)
    finally:
        conn.close()


def list_sessions(limit: int = 50) -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [session_out(r) for r in rows]
    finally:
        conn.close()


def startup_lock_info() -> dict[str, Any]:
    """重启后汇报：在映锁是否仍有效、待办更正作业数量。"""
    conn = connect()
    try:
        active = get_active_session_row(conn)
        pending = conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE status='pending' AND job_type='correction_apply'"
        ).fetchone()["c"]
        running = conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE status='running' AND job_type='correction_apply'"
        ).fetchone()["c"]
        return {
            "active_session": session_out(active) if active is not None else None,
            "pending_correction_jobs": int(pending),
            "running_correction_jobs": int(running),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- 更正提交（同步闸门 + 异步算完）

def submit_correction(
    target_seam_id: int,
    new_dmin: int,
    new_dmax: int,
    new_a: Optional[int] = None,
    new_b: Optional[int] = None,
    reason: Optional[str] = None,
) -> dict[str, Any]:
    """提交接缝更正。

    同步执行「退回闸门」：在写事务内取当时最新的已发档位，把目标接缝替换为
    更正后的区间/端点，做一次完整可行性判定。
      - 不可行 → 落一条 rejected 更正记录并抛 CorrectionRejected（HTTP 409），
        原接缝、原工单一律不动；
      - 可行   → 落 accepted 更正 + pending 作业，立即返回（HTTP 202），
        由后台 worker 异步应用并重算；领单/完工路径不等待该作业。
    """
    if new_dmin > new_dmax:
        raise DomainError(422, "INVALID_INTERVAL", f"更正区间非法：dmin={new_dmin} > dmax={new_dmax}")

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        target = conn.execute("SELECT * FROM seams WHERE id=? AND status='active'", (target_seam_id,)).fetchone()
        if target is None:
            raise DomainError(404, "SEAM_NOT_FOUND", f"待更正接缝 #{target_seam_id} 不存在或已失效")

        na = int(new_a) if new_a is not None else int(target["a"])
        nb = int(new_b) if new_b is not None else int(target["b"])
        if na == nb:
            raise DomainError(422, "INVALID_SEAM", f"更正后接缝两端不能是同一机号：{na}→{nb}")
        pnos = {r["machine_no"] for r in conn.execute("SELECT machine_no FROM projectors").fetchall()}
        if na not in pnos or nb not in pnos:
            raise DomainError(422, "UNKNOWN_MACHINE", f"更正接缝引用了未录入的机号：{na if na not in pnos else nb}")

        before = {
            "id": target["id"],
            "ordinal": target["ordinal"],
            "a": target["a"],
            "b": target["b"],
            "dmin": target["dmin"],
            "dmax": target["dmax"],
            "version": target["version"],
        }
        after = {"a": na, "b": nb, "dmin": int(new_dmin), "dmax": int(new_dmax)}

        proposed: list[Seam] = []
        for r in conn.execute("SELECT * FROM seams WHERE status='active' ORDER BY ordinal, id").fetchall():
            if r["id"] == target_seam_id:
                proposed.append(
                    Seam(id=r["id"], ordinal=r["ordinal"], a=na, b=nb,
                         dmin=int(new_dmin), dmax=int(new_dmax), version=r["version"])
                )
            else:
                proposed.append(
                    Seam(id=r["id"], ordinal=r["ordinal"], a=r["a"], b=r["b"],
                         dmin=r["dmin"], dmax=r["dmax"], version=r["version"])
                )

        projectors = load_projectors(conn)
        fixed = load_fixed_gears(conn)
        conflict = conflict_report(projectors, proposed, fixed)

        seq = _next_seq(conn, "correction_seq")
        correction_no = f"CR-{seq:04d}"
        ts = now_ts()

        if conflict is not None:
            cur = conn.execute(
                "INSERT INTO corrections(correction_no, target_seam_id, new_a, new_b, new_dmin, new_dmax, "
                "reason, status, before_json, after_json, reject_reason, conflict_json, created_at, decided_at) "
                "VALUES(?,?,?,?,?,?,?,'rejected',?,?,?,?,?,?)",
                (
                    correction_no, target_seam_id, na, nb, int(new_dmin), int(new_dmax), reason,
                    json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
                    conflict["message"], json.dumps(conflict, ensure_ascii=False), ts, ts,
                ),
            )
            cid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM corrections WHERE id=?", (cid,)).fetchone()
            conn.commit()
            corr = correction_out(row)
            log.info("correction %s rejected on seam %s: %s", correction_no, target_seam_id, conflict["message"])
            raise CorrectionRejected(corr, conflict)

        cur = conn.execute(
            "INSERT INTO corrections(correction_no, target_seam_id, new_a, new_b, new_dmin, new_dmax, "
            "reason, status, before_json, after_json, created_at, decided_at) "
            "VALUES(?,?,?,?,?,?,?,'accepted',?,?,?,?)",
            (
                correction_no, target_seam_id, na, nb, int(new_dmin), int(new_dmax), reason,
                json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), ts, ts,
            ),
        )
        cid = int(cur.lastrowid)
        jcur = conn.execute(
            "INSERT INTO jobs(job_type, ref_id, status, payload, created_at) VALUES('correction_apply',?,'pending',?,?)",
            (cid, json.dumps({"correction_no": correction_no}, ensure_ascii=False), ts),
        )
        job_id = int(jcur.lastrowid)
        crow = conn.execute("SELECT * FROM corrections WHERE id=?", (cid,)).fetchone()
        jrow = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        conn.commit()
        log.info("correction %s accepted on seam %s -> job %s queued", correction_no, target_seam_id, job_id)
        return {"correction": correction_out(crow), "job": job_out(jrow)}
    except CorrectionRejected:
        # 拒绝记录已随事务提交；这里不能 rollback 掉它。
        raise
    except DomainError:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 后台 worker

def claim_pending_job() -> Optional[dict[str, Any]]:
    """认领一个待处理作业（短事务）。无作业或放映中均返回 None。

    在映期间更正作业一律不认领（含进程重启后仍处于 pending 的作业），
    保证「已在重算的也得等到散场才能生效」。
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if get_active_session_row(conn) is not None:
            conn.commit()
            return None
        row = conn.execute(
            "SELECT * FROM jobs WHERE status='pending' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        ts = now_ts()
        conn.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (ts, row["id"]))
        conn.execute("UPDATE corrections SET status='applying' WHERE id=?", (row["ref_id"],))
        conn.commit()
        return job_out(conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def run_correction_job(job_id: int) -> None:
    """执行一次更正作业：重算（可含人为延时）→ 短事务内复核并应用。"""
    conn = connect()
    try:
        job_row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job_row is None:
            return
        corr_row = conn.execute("SELECT * FROM corrections WHERE id=?", (job_row["ref_id"],)).fetchone()
        if corr_row is None:
            raise DomainError(404, "CORRECTION_NOT_FOUND", f"更正单 {job_row['ref_id']} 不存在")
        corr = correction_out(corr_row)
        target_id = corr["target_seam_id"]
        after = corr["after"]
    finally:
        conn.close()

    # —— 「更正算」阶段：不持有任何写锁，领单/完工可照常进行 ——
    read_conn = connect()
    try:
        projectors = load_projectors(read_conn)
        seams = load_active_seams(read_conn)
        fixed = load_fixed_gears(read_conn)
    finally:
        read_conn.close()

    if config.RECOMPUTE_DELAY_SECONDS > 0:
        log.info("job %s: simulated recompute delay %.2fs", job_id, config.RECOMPUTE_DELAY_SECONDS)
        import time
        time.sleep(config.RECOMPUTE_DELAY_SECONDS)

    proposed = [
        Seam(id=s.id, ordinal=s.ordinal,
             a=after["a"] if s.id == target_id else s.a,
             b=after["b"] if s.id == target_id else s.b,
             dmin=after["dmin"] if s.id == target_id else s.dmin,
             dmax=after["dmax"] if s.id == target_id else s.dmax,
             version=s.version)
        for s in seams
    ]
    conflict = conflict_report(projectors, proposed, fixed)
    assignment = solve_assignment(projectors, proposed, fixed) if conflict is None else None

    # —— 应用阶段：短写事务，按最新已发档位再复核一次 ——
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # 放映锁优先于应用：重算期间开场（或重启后仍在映），本单退回待办，
        # 已算结果丢弃；散场后续办时按届时现场重新复核。
        active = get_active_session_row(conn)
        if active is not None:
            conn.execute(
                "UPDATE jobs SET status='pending', started_at=NULL WHERE id=?", (job_id,)
            )
            conn.execute("UPDATE corrections SET status='accepted' WHERE id=?", (corr["id"],))
            conn.commit()
            log.info("job %s correction %s deferred: session %s active; will resume after closing",
                     job_id, corr["id"], active["session_no"])
            return
        target = conn.execute("SELECT * FROM seams WHERE id=? AND status='active'", (target_id,)).fetchone()
        if target is None:
            raise DomainError(404, "SEAM_NOT_FOUND", f"接缝 #{target_id} 已不存在")
        latest_fixed = load_fixed_gears(conn)
        latest_seams = load_active_seams(conn)
        latest_proposed = [
            Seam(id=s.id, ordinal=s.ordinal,
                 a=after["a"] if s.id == target_id else s.a,
                 b=after["b"] if s.id == target_id else s.b,
                 dmin=after["dmin"] if s.id == target_id else s.dmin,
                 dmax=after["dmax"] if s.id == target_id else s.dmax,
                 version=s.version)
            for s in latest_seams
        ]
        late_conflict = conflict_report(
            load_projectors(conn), latest_proposed, latest_fixed
        )
        ts = now_ts()
        if late_conflict is not None:
            conn.execute(
                "UPDATE corrections SET status='rejected', reject_reason=?, conflict_json=?, decided_at=? "
                "WHERE id=?",
                (late_conflict["message"], json.dumps(late_conflict, ensure_ascii=False), ts, corr["id"]),
            )
            conn.execute(
                "UPDATE jobs SET status='done', result=?, finished_at=? WHERE id=?",
                (json.dumps({"applied": False, "reason": "apply-time recheck failed", "conflict": late_conflict},
                            ensure_ascii=False), ts, job_id),
            )
            log.warning("job %s correction %s rejected at apply time", job_id, corr["id"])
        else:
            conn.execute(
                "UPDATE seams SET a=?, b=?, dmin=?, dmax=?, version=version+1, correction_id=?, updated_at=? "
                "WHERE id=?",
                (after["a"], after["b"], after["dmin"], after["dmax"], corr["id"], ts, target_id),
            )
            snapshot = {"reference_assignment": assignment, "recomputed_at": ts}
            conn.execute(
                "UPDATE corrections SET status='applied', applied_at=?, decided_at=COALESCE(decided_at, ?), "
                "snapshot_json=? WHERE id=?",
                (ts, ts, json.dumps(snapshot, ensure_ascii=False), corr["id"]),
            )
            conn.execute(
                "UPDATE jobs SET status='done', result=?, finished_at=? WHERE id=?",
                (json.dumps({"applied": True, "reference_assignment": assignment}, ensure_ascii=False), ts, job_id),
            )
            log.info("job %s correction %s applied to seam %s", job_id, corr["id"], target_id)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        err_conn = connect()
        try:
            err_conn.execute("BEGIN IMMEDIATE")
            err_conn.execute("UPDATE jobs SET status='error', error=?, finished_at=? WHERE id=?",
                             (repr(exc), now_ts(), job_id))
            err_conn.execute("UPDATE corrections SET status='failed' WHERE id=?", (corr["id"],))
            err_conn.commit()
        except Exception:
            err_conn.rollback()
        finally:
            err_conn.close()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 重置 / 种子

def reset_all() -> None:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        require_no_active_session(conn, "全场重置")
        for table in ("corrections", "jobs", "orders", "seams", "projectors", "sessions", "meta"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM sqlite_sequence")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    log.info("all venue data reset")


def seed_demo_if_empty() -> bool:
    """库为空时载入内置演示场景，返回是否执行了种子。"""
    conn = connect()
    try:
        count = conn.execute("SELECT COUNT(*) AS c FROM projectors").fetchone()["c"]
        if count > 0:
            return False
        conn.execute("BEGIN IMMEDIATE")
        ts = now_ts()
        for p in demo.DEMO_PROJECTORS:
            conn.execute(
                "INSERT INTO projectors(machine_no, lo, hi, created_at) VALUES(?,?,?,?)",
                (p["machine_no"], p["lo"], p["hi"], ts),
            )
        ordinal = 0
        for s in demo.DEMO_SEAMS:
            ordinal += 1
            conn.execute(
                "INSERT INTO seams(ordinal, a, b, dmin, dmax, version, status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,1,'active',?,?)",
                (ordinal, s["a"], s["b"], s["dmin"], s["dmax"], ts, ts),
            )
        conn.commit()
        log.info("demo scenario seeded: %d projectors, %d seams", len(demo.DEMO_PROJECTORS), ordinal)
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ping() -> bool:
    conn = connect()
    try:
        conn.execute("SELECT 1").fetchone()
        return True
    finally:
        conn.close()
