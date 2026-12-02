# -*- coding: utf-8 -*-
"""coldspan-08 · 峰值门槛门闩与冷链快照表。

工程形态（本段敲定的被选边）：
- 峰值门槛键（gate_key）连同「正式集合峰值 / 门槛值 / 峰值签」记入
  ``cold_chain_snapshot`` 冷链快照表；关闭写口在关事件前必须经本模块判定；
- 关闭请求只携带状态与班次，**不得自带峰值/门槛**；峰值永远改读正式事件档
  （excursion 正式集合）并与快照门槛键核对；
- 判定结论（含拒因、峰值签）同时供 excursion 写口、survey 事件灯、
  bypass 影子账册复用，保证三服务读的是同一把门槛。
"""
from __future__ import annotations

import hashlib
from typing import Any

from db import connect, now_iso

GATE_KEY_PREFIX = "peak-gate"

REFRESH_FRESH = "fresh"
REFRESH_REJECTED = "rejected_refreshed"   # 就地拒回刷：拒关并刷新快照状态
REFRESH_CLOSED = "closed_verified"        # 达峰关闭后核验落账

# 浮点比较容差：峰值恰等于门槛视为「已到门槛」，允许关闭。
_EPS = 1e-9


def gate_key(box_code: str, event_id: int | None) -> str:
    return f"{GATE_KEY_PREFIX}:{box_code}:{event_id}"


def fmt_num(value: float) -> str:
    """稳定的数字串：6.2 -> '6.2'，8.0 -> '8.0'，9.6 -> '9.6'。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    if f == int(f):
        return f"{f:.1f}"
    return f"{f:g}"


def peak_signature(box_code: str, event_id: int | None, peak_c: float, threshold_c: float) -> str:
    """峰值签：对「箱号+事件+正式峰值+门槛」取 sha256 前 16 位。

    旁路指纹集据此把违规关闭影子与冷链快照峰值绑成同一指纹。
    """
    raw = f"{box_code}|{event_id}|{fmt_num(peak_c)}|{fmt_num(threshold_c)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _decision(
    *,
    box_code: str,
    event_id: int | None,
    peak_c: float,
    threshold_c: float,
    snapshot_id: int | None = None,
    refresh_state: str | None = None,
) -> dict[str, Any]:
    peak_c = float(peak_c)
    threshold_c = float(threshold_c)
    key = gate_key(box_code, event_id)
    signature = peak_signature(box_code, event_id, peak_c, threshold_c)
    reached = peak_c >= threshold_c - _EPS
    if reached:
        reason = f"峰值{fmt_num(peak_c)}℃已达门槛{fmt_num(threshold_c)}℃（门槛键 {key}），允许关闭"
    else:
        reason = (
            f"峰值{fmt_num(peak_c)}℃未达门槛{fmt_num(threshold_c)}℃"
            f"（门槛键 {key}），禁止关闭超温事件；请回看记录仪峰值并核对冷链快照门槛"
        )
    return {
        "allowed": reached,
        "gate_ok": reached,
        "reached": reached,
        "reason": reason,
        "peak_c": peak_c,
        "threshold_c": threshold_c,
        "gate_key": key,
        "signature": signature,
        "snapshot_id": snapshot_id,
        "refresh_state": refresh_state,
        "box_code": box_code,
        "event_id": event_id,
    }


def record_snapshot(
    *,
    box_code: str,
    event_id: int | None,
    peak_c: float,
    threshold_c: float,
    actor: str,
    gate_side: str = "official",
    refresh_state: str = REFRESH_FRESH,
    last_reject_reason: str | None = None,
) -> dict[str, Any]:
    """把峰值门槛键记入冷链快照表（按 箱+事件+键 幂等 upsert）。"""
    key = gate_key(box_code, event_id)
    signature = peak_signature(box_code, event_id, peak_c, threshold_c)
    ts = now_iso()
    with connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO cold_chain_snapshot
                (box_code, event_id, gate_key, peak_c, threshold_c, gate_side,
                 peak_signature, refresh_state, last_reject_reason, actor,
                 created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(box_code, event_id, gate_key) DO UPDATE SET
                peak_c=excluded.peak_c,
                threshold_c=excluded.threshold_c,
                gate_side=excluded.gate_side,
                peak_signature=excluded.peak_signature,
                refresh_state=excluded.refresh_state,
                last_reject_reason=excluded.last_reject_reason,
                actor=excluded.actor,
                updated_at=excluded.updated_at
            """,
            (
                box_code,
                event_id,
                key,
                float(peak_c),
                float(threshold_c),
                gate_side,
                signature,
                refresh_state,
                last_reject_reason,
                actor,
                ts,
                ts,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM cold_chain_snapshot WHERE box_code=? AND event_id=? AND gate_key=?",
            (box_code, event_id, key),
        ).fetchone()
    return dict(row) if row else {
        "box_code": box_code,
        "event_id": event_id,
        "gate_key": key,
        "peak_signature": signature,
        "refresh_state": refresh_state,
        "id": int(cur.lastrowid),
    }


def ensure_snapshot(event: dict[str, Any], actor: str = "system") -> dict[str, Any]:
    """事件建档/关闭前确保快照门槛键存在（正式集合峰值落快照）。"""
    existing = get_snapshot_for_event(event["id"])
    if existing:
        return existing
    return record_snapshot(
        box_code=event["box_code"],
        event_id=event["id"],
        peak_c=event["peak_c"],
        threshold_c=event["threshold_c"],
        actor=actor,
    )


def get_snapshot_for_event(event_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM cold_chain_snapshot WHERE event_id=? ORDER BY id DESC LIMIT 1",
            (event_id,),
        ).fetchone()
    return dict(row) if row else None


def get_snapshot_for_box(box_code: str, event_id: int | None = None) -> dict[str, Any] | None:
    with connect() as conn:
        if event_id is not None:
            row = conn.execute(
                "SELECT * FROM cold_chain_snapshot WHERE box_code=? AND event_id=? ORDER BY id DESC LIMIT 1",
                (box_code, event_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM cold_chain_snapshot WHERE box_code=? ORDER BY id DESC LIMIT 1",
                (box_code,),
            ).fetchone()
    return dict(row) if row else None


def mark_refresh(event_id: int, refresh_state: str, reason: str | None = None) -> None:
    """就地拒回刷 / 关闭核验：更新快照刷新状态。"""
    with connect() as conn:
        conn.execute(
            """
            UPDATE cold_chain_snapshot
               SET refresh_state=?, last_reject_reason=COALESCE(?, last_reject_reason),
                   updated_at=?
             WHERE event_id=?
            """,
            (refresh_state, reason, now_iso(), event_id),
        )
        conn.commit()


def evaluate(event: dict[str, Any], snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """对事件做峰值门槛判定。

    优先采用冷链快照表记录的门槛键数值（关闭前已 ensure）；快照缺失时
    回退正式事件档自身的 peak_c/threshold_c（正式集合）。
    """
    snap = snapshot if snapshot is not None else get_snapshot_for_event(event["id"])
    if snap is not None:
        peak_c = snap["peak_c"]
        threshold_c = snap["threshold_c"]
        return _decision(
            box_code=event["box_code"],
            event_id=event["id"],
            peak_c=peak_c,
            threshold_c=threshold_c,
            snapshot_id=snap.get("id"),
            refresh_state=snap.get("refresh_state"),
        )
    return _decision(
        box_code=event["box_code"],
        event_id=event["id"],
        peak_c=event["peak_c"],
        threshold_c=event["threshold_c"],
    )
