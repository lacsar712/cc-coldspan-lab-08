# -*- coding: utf-8 -*-
"""SQLite for 冷链跨段中转台."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DATA_DIR = Path(os.environ.get("COLDSPAN_DATA", "/data"))
DB_PATH = DATA_DIR / "coldspan.sqlite3"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lane_zone (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_code TEXT NOT NULL UNIQUE,
    zone_name TEXT NOT NULL,
    temp_set_c REAL NOT NULL,
    status TEXT NOT NULL DEFAULT '停用',
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS intake_lot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    lane_code TEXT NOT NULL,
    product_sku TEXT NOT NULL,
    qty INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT '影收',
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS logger_bind (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code TEXT NOT NULL,
    logger_no TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '有效',
    bound_at TEXT NOT NULL,
    unbound_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS excursion (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code TEXT NOT NULL,
    peak_c REAL NOT NULL,
    threshold_c REAL NOT NULL,
    status TEXT NOT NULL DEFAULT '未关',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hold_box (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '扣留中',
    placed_at TEXT NOT NULL,
    released_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS release_cert (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cert_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    cert_kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '草案',
    issued_at TEXT,
    void_reason TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_seal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seal_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    route_seg TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '完好',
    sealed_at TEXT NOT NULL,
    broken_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoff_survey (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    kit_light TEXT NOT NULL DEFAULT '未齐',
    status TEXT NOT NULL DEFAULT '待贯验',
    concluded_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_trail (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL,
    entity_id INTEGER,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- coldspan-08：冷链快照表。峰值门槛键（gate_key）连同正式集合峰值/门槛/峰值签落表，
-- 关闭前的门槛判定以本表记录的门槛键为准，关闭请求不得自带峰值。
CREATE TABLE IF NOT EXISTS cold_chain_snapshot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code TEXT NOT NULL,
    event_id INTEGER,
    gate_key TEXT NOT NULL,
    peak_c REAL NOT NULL,
    threshold_c REAL NOT NULL,
    gate_side TEXT NOT NULL DEFAULT 'official',
    peak_signature TEXT NOT NULL,
    refresh_state TEXT NOT NULL DEFAULT 'fresh',
    last_reject_reason TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(box_code, event_id, gate_key)
);

-- coldspan-08：中转旁路账册。未达门槛却发起关闭的「违规关闭影子」沉在这里，
-- 与 audit_trail 外档在同一事务内双写两轨。
CREATE TABLE IF NOT EXISTS transit_bypass_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    event_id INTEGER,
    action TEXT NOT NULL DEFAULT 'close_rejected',
    shift_tag TEXT,
    actor TEXT NOT NULL,
    peak_c REAL,
    threshold_c REAL,
    peak_signature TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    reject_reason TEXT NOT NULL,
    track TEXT NOT NULL DEFAULT 'bypass',
    created_at TEXT NOT NULL
);

-- coldspan-08：箱号锁（归属 hold_svc 箱号锁口）。同一箱号的关闭/扣留争用串行化。
CREATE TABLE IF NOT EXISTS box_lock (
    box_code TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    shift_tag TEXT,
    locked_at TEXT NOT NULL,
    expires_at TEXT,
    created_at TEXT NOT NULL
);

-- coldspan-08：正式关闭日志。同一事件只允许一条正式关闭，数据库层兜底防双关。
CREATE TABLE IF NOT EXISTS excursion_close_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    actor TEXT NOT NULL,
    shift_tag TEXT,
    peak_c REAL NOT NULL,
    threshold_c REAL NOT NULL,
    gate_key TEXT NOT NULL,
    signature TEXT NOT NULL,
    closed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bypass_box ON transit_bypass_ledger(box_code, event_id);
CREATE INDEX IF NOT EXISTS idx_snapshot_box ON cold_chain_snapshot(box_code, event_id);
CREATE INDEX IF NOT EXISTS idx_close_log_box ON excursion_close_log(box_code);
"""

BUSINESS_TABLES = (
    "lane_zone",
    "intake_lot",
    "logger_bind",
    "excursion",
    "hold_box",
    "release_cert",
    "route_seal",
    "handoff_survey",
)

# coldspan-08 新增的门槛/旁路/锁/关闭日志表（同样允许 count_table 白名单访问）。
CS08_TABLES = (
    "cold_chain_snapshot",
    "transit_bypass_ledger",
    "box_lock",
    "excursion_close_log",
)

# health 计数同时提供页面短键，与 linkage.lab_overview 的 counts 命名对齐。
SHORT_KEY_ALIASES = {
    "lane_zone": "lanes",
    "intake_lot": "intake",
    "logger_bind": "loggers",
    "excursion": "excursions",
    "hold_box": "holds",
    "release_cert": "releases",
    "route_seal": "seals",
    "handoff_survey": "surveys",
    "cold_chain_snapshot": "cold_snapshots",
    "transit_bypass_ledger": "bypass_ledger",
    "box_lock": "box_locks",
    "excursion_close_log": "close_logs",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    ensure_db()
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def audit(entity: str, entity_id: int | None, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_trail(entity, entity_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (entity, entity_id, action, detail, actor, now_iso()),
        )
        conn.commit()


def count_table(table: str) -> int:
    if table not in BUSINESS_TABLES and table != "audit_trail" and table not in CS08_TABLES:
        raise ValueError(f"拒绝查询未知表 {table}")
    with connect() as conn:
        return int(conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"])


def recent_audit(limit: int = 30) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_trail ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def table_status_histogram(table: str) -> dict[str, int]:
    if table not in BUSINESS_TABLES:
        raise ValueError(f"拒绝统计未知表 {table}")
    with connect() as conn:
        rows = conn.execute(f"SELECT status, COUNT(*) AS c FROM {table} GROUP BY status").fetchall()
    return {str(r["status"]): int(r["c"]) for r in rows}


def fetch_by_box(table: str, box_code: str, limit: int = 20) -> list[dict[str, Any]]:
    if table not in BUSINESS_TABLES and table not in CS08_TABLES:
        raise ValueError(f"拒绝按箱查询未知表 {table}")
    # lane_zone 无 box_code
    if table == "lane_zone":
        return []
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE box_code=? ORDER BY id DESC LIMIT ?",
            (box_code, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def health_snapshot() -> dict[str, Any]:
    counts: dict[str, int] = {t: count_table(t) for t in (*BUSINESS_TABLES, *CS08_TABLES)}
    counts["audit"] = count_table("audit_trail")
    # 页面短键别名（intake / excursions / ...），兼容既有健康联检读法。
    for full, short in SHORT_KEY_ALIASES.items():
        if full in counts:
            counts[short] = counts[full]
    return {
        "db_path": str(DB_PATH),
        "counts": counts,
        "audit": counts["audit"],
        "generated_at": now_iso(),
    }
