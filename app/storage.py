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
from .solver import Projector, Seam, nearest_choice, conflict_report, solve_assignment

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
        conn.executescript(SCHEMA)
    finally:
        conn.close()
    log.info("database initialized at %s", config.DB_PATH)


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
    """认领一个待处理作业（短事务）。无作业返回 None。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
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
        for table in ("corrections", "jobs", "orders", "seams", "projectors", "meta"):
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
