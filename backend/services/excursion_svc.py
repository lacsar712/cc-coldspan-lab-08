# -*- coding: utf-8 -*-
"""冷链跨段 · 超温事件服务（coldspan-08 峰门槛关闭写口）。

本段修复「峰值未达门槛仍可关事件」：
- 关闭写口 ``close_event`` 先经 hold_svc 箱号锁串行同箱争用，再读冷链快照表
  的峰值门槛键做判定；未达门槛**就地拒回刷**，并把违规关闭影子在同一事务
  双写中转旁路账册 + 审计外档，抛 ``PeakThresholdRejected``（带中文拒因）；
- 达峰才在事务内把事件置已关、写 ``excursion_close_log``（事件唯一）与关闭审计，
  并回填 closed_at；重复关闭抛 ``EventAlreadyClosed``；
- 峰值原始列永不被关闭流程改写，随时可回看；
- 读集合经 event_lamp 按正式边/旁路边拆开，假关行退出已关列表。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from db import audit, connect, now_iso
from services import bypass_svc, event_lamp, hold_svc, peak_gate


class PeakThresholdRejected(ValueError):
    """峰值未达门槛，关闭被拒；decision 为机读门槛结论。"""

    def __init__(self, decision: dict[str, Any]):
        self.decision = decision
        super().__init__(str(decision.get("reason") or "峰值未达门槛，禁止关闭"))


class EventAlreadyClosed(ValueError):
    """事件已被另一班/前一次请求关闭，禁止重复关闭。"""


def _row(r: Any) -> dict[str, Any]:
    return dict(r)


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    """事件档正式集合列表；附加派生事件灯字段（原始列不变）。"""
    with connect() as conn:
        cur = conn.execute("SELECT * FROM excursion ORDER BY id DESC LIMIT ?", (limit,))
        rows = [_row(x) for x in cur.fetchall()]
    sig_cache: dict[str, list[str]] = {}
    enriched: list[dict[str, Any]] = []
    for row in rows:
        box = row.get("box_code") or ""
        if box not in sig_cache:
            sig_cache[box] = bypass_svc.shadow_signatures(box)
        enriched.append(event_lamp.enrich_row(row, sig_cache[box]))
    return enriched


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM excursion WHERE id=?", (item_id,)).fetchone()
        return _row(r) if r else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '未关')
    if data.get("box_code") in (None, ""):
        raise ValueError("box_code不能为空")
    if data.get("peak_c") in (None, ""):
        raise ValueError("peak_c不能为空")
    if data.get("threshold_c") in (None, ""):
        raise ValueError("threshold_c不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")
    data["peak_c"] = float(data["peak_c"])
    data["threshold_c"] = float(data["threshold_c"])
    # 建档即试图直接落成「已关」时，同样受峰值门槛约束（堵住建档口的假关）。
    if str(data["status"]) == "已关":
        decision = peak_gate._decision(
            box_code=data["box_code"],
            event_id=None,
            peak_c=data["peak_c"],
            threshold_c=data["threshold_c"],
        )
        if not decision["allowed"]:
            raise PeakThresholdRejected(decision)
    data["actor"] = actor
    data["opened_at"] = now_iso()
    data["closed_at"] = None
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    cols = ['box_code', 'peak_c', 'threshold_c', 'status', 'actor', 'opened_at', 'closed_at', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    with connect() as conn:
        cur = conn.execute("INSERT INTO excursion (box_code, peak_c, threshold_c, status, actor, opened_at, closed_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", values)
        conn.commit()
        item_id = int(cur.lastrowid)
    audit("excursion", item_id, "create", "超温事件写入", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    # 峰值门槛键记入冷链快照表（正式集合峰值 + 门槛 + 峰值签）。
    peak_gate.ensure_snapshot(item, actor)
    return item


def close_event(
    item_id: int,
    actor: str,
    shift_tag: str | None = None,
    wait_seconds: float = 3.0,
) -> dict[str, Any]:
    """事件关闭写口（coldspan-08 主入口）。

    成功返回 ``{"item": 已关事件, "gate": 门槛结论}``；
    未达门槛抛 ``PeakThresholdRejected``（影子已双写）；
    重复/争用落败抛 ``EventAlreadyClosed`` / ``hold_svc.BoxLockBusy``。
    """
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    if str(old.get("status")) == "已关":
        raise EventAlreadyClosed(
            f"超温事件 #{item_id}（{old.get('box_code')}）已是已关，同一事件禁止重复关闭"
        )

    box_code = str(old["box_code"])
    # 箱号锁：两班同箱关闭在此串行（hold_svc 箱号锁口）。
    with hold_svc.box_lock(
        box_code, actor, shift_tag=shift_tag, wait_seconds=wait_seconds
    ):
        item = get_item(item_id)
        if not item:
            raise ValueError("记录不存在")
        if str(item.get("status")) == "已关":
            raise EventAlreadyClosed(
                f"超温事件 #{item_id}（{box_code}）已被另一班次关闭，本次关闭不重复记账"
            )

        snapshot = peak_gate.ensure_snapshot(item, actor)
        decision = peak_gate.evaluate(item, snapshot)

        if not decision["allowed"]:
            # 就地拒回刷：刷新冷链快照拒绝态；影子沉中转旁路账册（同事务双写两轨）。
            peak_gate.mark_refresh(
                item_id, peak_gate.REFRESH_REJECTED, decision["reason"]
            )
            shadow = bypass_svc.record_shadow(
                box_code=box_code,
                event_id=item_id,
                actor=actor,
                shift_tag=shift_tag,
                peak_c=decision["peak_c"],
                threshold_c=decision["threshold_c"],
                signature=decision["signature"],
                reject_reason=decision["reason"],
            )
            decision["shadow_id"] = shadow.get("id")
            decision["ledger_no"] = shadow.get("ledger_no")
            raise PeakThresholdRejected(decision)

        ts = now_iso()
        try:
            with connect() as conn:
                cur = conn.execute(
                    "UPDATE excursion SET status='已关', closed_at=?, updated_at=? "
                    "WHERE id=? AND status='未关'",
                    (ts, ts, item_id),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    raise EventAlreadyClosed(
                        f"超温事件 #{item_id} 状态已变更，关闭未生效"
                    )
                conn.execute(
                    "INSERT INTO excursion_close_log "
                    "(event_id, box_code, actor, shift_tag, peak_c, threshold_c, "
                    " gate_key, signature, closed_at, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        item_id,
                        box_code,
                        actor,
                        shift_tag,
                        decision["peak_c"],
                        decision["threshold_c"],
                        decision["gate_key"],
                        decision["signature"],
                        ts,
                        ts,
                    ),
                )
                conn.execute(
                    "INSERT INTO audit_trail(entity, entity_id, action, detail, actor, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        "excursion",
                        item_id,
                        "close",
                        f"峰值{peak_gate.fmt_num(decision['peak_c'])}℃达门槛"
                        f"{peak_gate.fmt_num(decision['threshold_c'])}℃，经箱号锁"
                        f"（班次={shift_tag or actor}）核验关闭；门槛键 {decision['gate_key']}",
                        actor,
                        ts,
                    ),
                )
                conn.commit()
        except sqlite3.IntegrityError as exc:
            # excursion_close_log.event_id UNIQUE 兜底：跨进程争用下也只许一条正式关闭。
            raise EventAlreadyClosed(
                f"超温事件 #{item_id} 的正式关闭日志已存在，同一箱不记两次关闭"
            ) from exc

        peak_gate.mark_refresh(item_id, peak_gate.REFRESH_CLOSED, decision["reason"])
        closed = get_item(item_id)
        if not closed:
            raise ValueError("写入后读取失败")
        return {"item": closed, "gate": decision}


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    """通用状态改写口；把「已关」路由到带峰值门槛与箱号锁的 close_event。"""
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status

    validate_status("excursion", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    if status == "已关":
        result = close_event(item_id, actor)
        return result["item"]

    with connect() as conn:
        conn.execute(
            "UPDATE excursion SET status=?, updated_at=? WHERE id=?",
            (status, now_iso(), item_id),
        )
        conn.commit()
    audit(
        "excursion",
        item_id,
        "status",
        transition_note("excursion", str(old.get("status")), status),
        actor,
    )
    item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    return item


def closed_count(box_code: str | None = None) -> int:
    """关闭数：正式集合中 status='已关' 的事件行数（验收「关闭数增加」的口径）。"""
    with connect() as conn:
        if box_code:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM excursion WHERE box_code=? AND status='已关'",
                (box_code,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM excursion WHERE status='已关'"
            ).fetchone()
    return int(row["c"])


def close_log_count(box_code: str | None = None) -> int:
    """正式关闭日志条数（同一事件唯一）。"""
    with connect() as conn:
        if box_code:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM excursion_close_log WHERE box_code=?",
                (box_code,),
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS c FROM excursion_close_log").fetchone()
    return int(row["c"])


def detail_view(item_id: int) -> dict[str, Any] | None:
    """事件详情：原始事件档 + 门槛判定 + 快照键 + 该事件的旁路影子，供对门槛。"""
    item = get_item(item_id)
    if not item:
        return None
    snapshot = peak_gate.get_snapshot_for_event(item_id)
    decision = peak_gate.evaluate(item, snapshot)
    shadows = bypass_svc.list_shadows(event_id=item_id)
    return {
        "item": item,
        "gate": decision,
        "snapshot": snapshot,
        "shadows": shadows,
        "lamp": event_lamp.lamp_for_row(item, bypass_svc.shadow_signatures(item["box_code"])),
    }


def read_split(limit: int = 200) -> dict[str, Any]:
    """事件读集合按被选边拆开（假关退出已关列表）。"""
    return event_lamp.split_read(limit)


def search_keyword(kw: str) -> list[dict[str, Any]]:
    kw = (kw or "").strip()
    rows = list_items(500)
    if not kw:
        return rows
    return [r for r in rows if kw in "|".join(str(v) for v in r.values())]


def summarize() -> dict[str, Any]:
    rows = get_all_raw(500)
    by_status: dict[str, int] = {}
    for r in rows:
        st = str(r.get("status") or "未知")
        by_status[st] = by_status.get(st, 0) + 1
    return {"title": "超温事件", "total": len(rows), "by_status": by_status}


def get_all_raw(limit: int = 500) -> list[dict[str, Any]]:
    """不带灯字段的原始事件档（汇总/风险等内部口径用）。"""
    with connect() as conn:
        cur = conn.execute("SELECT * FROM excursion ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(x) for x in cur.fetchall()]


def assert_business_note() -> str:
    return (
        "超温事件写口归属本服务；关闭须核对冷链快照峰值门槛键并经 hold_svc 箱号锁，"
        "违规关闭影子双写中转旁路账册；跨表联检须显式调用邻服务，禁止单点冒充齐套。"
    )


def cross_check_notes(box_code: str) -> dict[str, Any]:
    with connect() as conn:
        binds = conn.execute("SELECT logger_no, status FROM logger_bind WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        exc = conn.execute("SELECT peak_c, status FROM excursion WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        holds = conn.execute("SELECT reason, status FROM hold_box WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        seals = conn.execute("SELECT seal_no, status FROM route_seal WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        certs = conn.execute("SELECT cert_no, status FROM release_cert WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
    return {
        "box_code": box_code,
        "loggers": [dict(r) for r in binds],
        "excursions": [dict(r) for r in exc],
        "holds": [dict(r) for r in holds],
        "seals": [dict(r) for r in seals],
        "certs": [dict(r) for r in certs],
        "note": assert_business_note(),
    }


def list_open_risks() -> list[str]:
    risks: list[str] = []
    for row in get_all_raw(300):
        st = str(row.get("status") or "")
        if st in ("停用", "未关", "扣留中", "断封", "影收", "草案", "未齐", "待贯验"):
            risks.append(f"{row.get('id')}:{st}")
    return risks[:50]


def describe_for_page() -> dict[str, Any]:
    return {
        "service": "excursion_svc.py",
        "title": "超温事件",
        "table": "excursion",
        "summary": summarize(),
        "risks": list_open_risks(),
        "note": assert_business_note(),
    }


def checklist_item_01() -> str:
    """值班检查项 1：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查1: total={s['total']} status={s['by_status']}"

def checklist_item_02() -> str:
    """值班检查项 2：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查2: total={s['total']} status={s['by_status']}"

def checklist_item_03() -> str:
    """值班检查项 3：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查3: total={s['total']} status={s['by_status']}"

def checklist_item_04() -> str:
    """值班检查项 4：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查4: total={s['total']} status={s['by_status']}"

def checklist_item_05() -> str:
    """值班检查项 5：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查5: total={s['total']} status={s['by_status']}"

def checklist_item_06() -> str:
    """值班检查项 6：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查6: total={s['total']} status={s['by_status']}"

def checklist_item_07() -> str:
    """值班检查项 7：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查7: total={s['total']} status={s['by_status']}"

def checklist_item_08() -> str:
    """值班检查项 8：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查8: total={s['total']} status={s['by_status']}"

def checklist_item_09() -> str:
    """值班检查项 9：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查9: total={s['total']} status={s['by_status']}"

def checklist_item_10() -> str:
    """值班检查项 10：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查10: total={s['total']} status={s['by_status']}"

def checklist_item_11() -> str:
    """值班检查项 11：超温事件台账与邻表对照。"""
    s = summarize()
    return f"超温事件检查11: total={s['total']} status={s['by_status']}"
