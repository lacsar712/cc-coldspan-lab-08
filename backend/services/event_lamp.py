# -*- coding: utf-8 -*-
"""coldspan-08 · 事件灯派生读模型（survey_svc 事件灯与 excursions 读集合共用）。

事件灯不再盲信 ``excursion.status`` 裸标志，而是：
1. 以冷链快照表记录的峰值门槛键 + 正式事件档峰值做门槛判定（正式边）；
2. 读取中转旁路账册的旁路指纹集峰值签做交叉指纹核对（旁路边）；
3. 把读集合按被选边拆开：``closed_verified``（达峰且正式关）、
   ``false_closed``（字面已关但峰值未达门槛的假关，须退出已关列表）、
   ``open_gated``（仍未关）。
"""
from __future__ import annotations

from typing import Any

from db import connect
from services import bypass_svc, peak_gate

LAMP_CLOSED = "已关"
LAMP_FALSE_CLOSED = "假关·未达门槛"
LAMP_OPEN_BELOW = "未关·未达门槛"
LAMP_OPEN_READY = "未关"

TONE_OK = "st-ok"
TONE_BAD = "st-bad"
TONE_WARN = "st-warn"
TONE_NEUTRAL = "st-neutral"


def lamp_for_row(row: dict[str, Any], shadow_sigs: list[str] | None = None) -> dict[str, Any]:
    """把一条 excursion 行判定为事件灯结论。"""
    decision = peak_gate.evaluate(row)
    shadow_sigs = shadow_sigs or []
    status = str(row.get("status") or "")
    is_closed_flag = status == "已关"
    gate_ok = bool(decision["gate_ok"])

    if is_closed_flag and gate_ok:
        lamp, tone, closed, false_closed = LAMP_CLOSED, TONE_OK, True, False
    elif is_closed_flag and not gate_ok:
        lamp, tone, closed, false_closed = LAMP_FALSE_CLOSED, TONE_BAD, False, True
    elif not is_closed_flag and not gate_ok:
        lamp, tone, closed, false_closed = LAMP_OPEN_BELOW, TONE_BAD, False, False
    else:
        lamp, tone, closed, false_closed = LAMP_OPEN_READY, TONE_WARN, False, False

    signature_matched = decision["signature"] in shadow_sigs if shadow_sigs else False
    return {
        "box_code": row.get("box_code"),
        "event_id": row.get("id"),
        "status": status,
        "lamp": lamp,
        "tone": tone,
        "closed": closed,
        "false_closed": false_closed,
        "gate_ok": gate_ok,
        "reason": decision["reason"],
        "peak_c": decision["peak_c"],
        "threshold_c": decision["threshold_c"],
        "gate_key": decision["gate_key"],
        "peak_signature": decision["signature"],
        "snapshot_id": decision.get("snapshot_id"),
        "bypass_signatures": list(shadow_sigs),
        "signature_matched": signature_matched,
    }


def _rows_for_box(conn, box_code: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM excursion WHERE box_code=? ORDER BY id ASC", (box_code,)
    ).fetchall()
    return [dict(r) for r in rows]


def lights_for_box(box_code: str) -> dict[str, Any]:
    """一个箱的事件灯总读口：以最新事件为主灯，附全部事件灯与旁路指纹集。"""
    with connect() as conn:
        rows = _rows_for_box(conn, box_code)
    shadow_sigs = bypass_svc.shadow_signatures(box_code)
    event_lamps = [lamp_for_row(r, shadow_sigs) for r in rows]
    if not event_lamps:
        return {
            "box_code": box_code,
            "status": None,
            "lamp": "无超温事件",
            "tone": TONE_NEUTRAL,
            "closed": False,
            "false_closed": False,
            "gate_ok": True,
            "reason": "该箱无超温事件档",
            "peak_c": None,
            "threshold_c": None,
            "gate_key": None,
            "peak_signature": None,
            "bypass_signatures": shadow_sigs,
            "signature_matched": False,
            "events": [],
        }
    latest = event_lamps[-1]
    latest = dict(latest)
    latest["events"] = event_lamps
    latest["bypass_signatures"] = shadow_sigs
    # 任一事件的峰值签命中旁路指纹集，即认为事件札读到了旁路指纹签。
    latest["signature_matched"] = any(
        e.get("peak_signature") in shadow_sigs for e in event_lamps
    ) or latest["signature_matched"]
    return latest


def all_lights(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        boxes = [
            r["box_code"]
            for r in conn.execute(
                "SELECT DISTINCT box_code FROM excursion ORDER BY box_code LIMIT ?",
                (limit,),
            ).fetchall()
        ]
    return [lights_for_box(box) for box in boxes]


def enrich_row(row: dict[str, Any], shadow_sigs: list[str] | None = None) -> dict[str, Any]:
    """给原始 excursion 行附加派生灯字段（不改写原始列）。"""
    lamp = lamp_for_row(row, shadow_sigs)
    out = dict(row)
    out["event_light"] = lamp["lamp"]
    out["light_tone"] = lamp["tone"]
    out["light_closed"] = lamp["closed"]
    out["false_closed"] = lamp["false_closed"]
    out["gate_ok"] = lamp["gate_ok"]
    out["gate_reason"] = lamp["reason"]
    out["gate_key"] = lamp["gate_key"]
    out["peak_signature"] = lamp["peak_signature"]
    out["signature_matched"] = lamp["signature_matched"]
    return out


def split_read(limit: int = 200) -> dict[str, Any]:
    """事件读集合按被选边拆开，假关从已关集合退出。"""
    with connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM excursion ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]
    sig_cache: dict[str, list[str]] = {}

    def sigs(box: str) -> list[str]:
        if box not in sig_cache:
            sig_cache[box] = bypass_svc.shadow_signatures(box)
        return sig_cache[box]

    items = [enrich_row(r, sigs(r["box_code"])) for r in rows]
    closed_verified = [r for r in items if r["light_closed"]]
    false_closed = [r for r in items if r["false_closed"]]
    open_gated = [r for r in items if not r["light_closed"] and not r["false_closed"]]
    return {
        "items": items,
        "closed_verified": closed_verified,
        "false_closed": false_closed,
        "open_gated": open_gated,
        "note": "事件读集合按正式边/旁路边拆开；字面已关但峰值未达门槛者归入假关，退出已关列表。",
    }
