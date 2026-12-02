# -*- coding: utf-8 -*-
"""coldspan-08 · 中转旁路账册（违规关闭影子轨）。

未达峰值门槛却发起关闭时，关闭写口就地拒回；同时把这次违规关闭的「影子」
沉入 ``transit_bypass_ledger`` 中转旁路账册，并在**同一事务**内双写
``audit_trail`` 审计外档（外档双写两轨）。survey_svc 的事件灯改读本账册的
旁路指纹集峰值签，与冷链快照签名联查影子对账。
"""
from __future__ import annotations

import json
import secrets
from typing import Any

from db import connect, now_iso
from services import peak_gate

TRACK_BYPASS = "bypass"
TRACK_AUDIT = "audit_main"

ACTION_CLOSE_REJECTED = "close_rejected"


def _ledger_no() -> str:
    return f"BYP-{now_iso().replace('-', '').replace(':', '')[:14]}-{secrets.token_hex(3)}"


def _fingerprint(
    *, ledger_no: str, box_code: str, event_id: int | None, action: str,
    peak_signature: str, created_at: str,
) -> str:
    import hashlib

    raw = f"{ledger_no}|{box_code}|{event_id}|{action}|{peak_signature}|{created_at}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def record_shadow(
    *,
    box_code: str,
    actor: str,
    reject_reason: str,
    event_id: int | None = None,
    shift_tag: str | None = None,
    peak_c: float | None = None,
    threshold_c: float | None = None,
    signature: str | None = None,
    action: str = ACTION_CLOSE_REJECTED,
) -> dict[str, Any]:
    """同事务双写：旁路账册影子 + 审计外档轨迹。返回账册行。"""
    created_at = now_iso()
    if signature is None and peak_c is not None and threshold_c is not None:
        signature = peak_gate.peak_signature(box_code, event_id, peak_c, threshold_c)
    signature = signature or ""
    ledger_no = _ledger_no()
    fingerprint = _fingerprint(
        ledger_no=ledger_no,
        box_code=box_code,
        event_id=event_id,
        action=action,
        peak_signature=signature,
        created_at=created_at,
    )
    detail = json.dumps(
        {
            "track": TRACK_AUDIT,
            "bypass_track": TRACK_BYPASS,
            "ledger_no": ledger_no,
            "action": action,
            "shift_tag": shift_tag,
            "peak_signature": signature,
            "fingerprint": fingerprint,
            "reject_reason": reject_reason,
            "dual_write": "same_transaction",
        },
        ensure_ascii=False,
    )
    with connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO transit_bypass_ledger
                (ledger_no, box_code, event_id, action, shift_tag, actor,
                 peak_c, threshold_c, peak_signature, fingerprint,
                 reject_reason, track, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                ledger_no,
                box_code,
                event_id,
                action,
                shift_tag,
                actor,
                peak_c,
                threshold_c,
                signature,
                fingerprint,
                reject_reason,
                TRACK_BYPASS,
                created_at,
            ),
        )
        shadow_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO audit_trail(entity, entity_id, action, detail, actor, created_at)
            VALUES (?,?,?,?,?,?)
            """,
            (
                "excursion_shadow",
                event_id,
                f"{action}_shadow",
                detail,
                actor,
                created_at,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM transit_bypass_ledger WHERE id=?", (shadow_id,)
        ).fetchone()
    return dict(row) if row else {"id": shadow_id, "ledger_no": ledger_no}


def list_shadows(
    box_code: str | None = None,
    event_id: int | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM transit_bypass_ledger WHERE 1=1"
    args: list[Any] = []
    if box_code:
        sql += " AND box_code=?"
        args.append(box_code)
    if event_id is not None:
        sql += " AND event_id=?"
        args.append(event_id)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def shadow_signatures(box_code: str) -> list[str]:
    """旁路指纹集：该箱全部影子的峰值签（去重、按出现顺序）。"""
    seen: list[str] = []
    for sh in list_shadows(box_code=box_code, limit=500):
        sig = sh.get("peak_signature") or ""
        if sig and sig not in seen:
            seen.append(sig)
    return seen


def _events_for_box(conn, box_code: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM excursion WHERE box_code=? ORDER BY id", (box_code,)
    ).fetchall()
    return [dict(r) for r in rows]


def reconcile(box_code: str) -> dict[str, Any]:
    """同事务视角的联查影子对账：正式事件/关闭日志 vs 旁路影子 vs 快照峰值签。"""
    shadows = list_shadows(box_code=box_code, limit=500)
    with connect() as conn:
        events = _events_for_box(conn, box_code)
        close_logs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM excursion_close_log WHERE box_code=? ORDER BY id",
                (box_code,),
            ).fetchall()
        ]
    official_closed = [e for e in events if e["status"] == "已关"]
    open_events = [e for e in events if e["status"] == "未关"]

    sig_match: list[bool] = []
    for sh in shadows:
        snap = peak_gate.get_snapshot_for_event(sh["event_id"]) if sh.get("event_id") else None
        sig_match.append(bool(snap and snap.get("peak_signature") == sh.get("peak_signature")))

    # 正式已关事件必须有唯一关闭日志兜底
    closed_logged = {log["event_id"] for log in close_logs}
    closure_consistent = all(e["id"] in closed_logged for e in official_closed)

    latest_shadow = shadows[0] if shadows else None
    snapshot_signature = ""
    if latest_shadow and latest_shadow.get("event_id") is not None:
        snap = peak_gate.get_snapshot_for_event(latest_shadow["event_id"])
        snapshot_signature = (snap or {}).get("peak_signature") or ""
    if not snapshot_signature:
        snap = peak_gate.get_snapshot_for_box(box_code)
        snapshot_signature = (snap or {}).get("peak_signature") or ""

    reconciled = (
        all(sig_match)
        and closure_consistent
        and all(sh.get("fingerprint") for sh in shadows)
    )
    return {
        "box_code": box_code,
        "events": events,
        "official_closed": official_closed,
        "open_events": open_events,
        "close_logs": close_logs,
        "shadows": shadows,
        "shadow_count": len(shadows),
        "shadow_signatures": shadow_signatures(box_code),
        "snapshot_signature": snapshot_signature,
        "signature_matches": sig_match,
        "closure_consistent": closure_consistent,
        "reconciled": bool(reconciled),
        "note": "同事务双写联查：正式关闭轨与旁路影子轨按峰值签对账，禁止单点冒充齐套。",
    }
