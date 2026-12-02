# -*- coding: utf-8 -*-
"""争用失败测（hold_svc · 箱号锁）。

复现并验收：两班同时去关巴苗托11 的超温事件、箱号各关一次——
旧代码两个请求都成功、同一箱记两次关闭。修复后：
1. hold_svc 提供箱号锁（box_lock 表 + 互斥获取/释放）；
2. 低峰事件的双班并发关闭：两次都被门槛拒回，正式关闭数为 0，
   中转旁路账册留下甲班/乙班两条影子（各自可对账），绝不记两次正式关闭；
3. 达峰事件同一事件双班并发关闭：恰好一次成功、一次被拦，
   正式关闭日志/关闭计数恰为 1；
4. 护栏：记录仪绑箱不改绑、廊道名册不改温区、扣留匣保持原押。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services import bypass_svc, excursion_svc, hold_svc, lane_svc, logger_svc  # noqa: E402


def _run_concurrent(targets):
    """targets: list of callables -> (name, outcome)；Barrier 保证同时起步。"""
    barrier = threading.Barrier(len(targets))
    outcomes: list[tuple[str, object]] = []
    lock = threading.Lock()

    def worker(name, fn):
        barrier.wait()
        try:
            value = fn()
            with lock:
                outcomes.append((name, ("OK", value)))
        except Exception as exc:  # noqa: BLE001 - 争用场景需要收集每个班次的结局
            with lock:
                outcomes.append((name, ("RAISE", f"{type(exc).__name__}: {exc}")))

    threads = [threading.Thread(target=worker, args=(name, fn)) for name, fn in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads), "并发线程超时未结束"
    return outcomes


def test_c1_box_lock_is_mutually_exclusive(cs08):
    """hold_svc 箱号锁：同一箱号同时只许一个持锁者，释放后可再取。"""
    box = cs08.BAMI
    first = hold_svc.acquire_box_lock(box, "甲班", shift_tag="甲班", wait_seconds=0.1)
    assert first["box_code"] == box and first["holder"] == "甲班"
    with pytest.raises(hold_svc.BoxLockBusy):
        hold_svc.acquire_box_lock(box, "乙班", shift_tag="乙班", wait_seconds=0.1)
    assert hold_svc.lock_holder(box)["holder"] == "甲班"
    hold_svc.release_box_lock(box, "甲班")
    assert hold_svc.lock_holder(box) is None
    second = hold_svc.acquire_box_lock(box, "乙班", shift_tag="乙班", wait_seconds=0.1)
    assert second["holder"] == "乙班"
    hold_svc.release_box_lock(box, "乙班")
    # 上下文管理器形态
    with hold_svc.box_lock(box, "甲班", shift_tag="甲班", wait_seconds=0.1):
        assert hold_svc.lock_holder(box)["holder"] == "甲班"
    assert hold_svc.lock_holder(box) is None


def test_c2_two_shifts_concurrent_low_peak_both_rejected_no_double_closure(cs08):
    """巴苗托11 低峰：两班并发关同一事件 → 双双门槛拒回；正式关闭 0；影子两条。"""
    event_id = cs08.low["id"]

    def close_as(shift):
        return excursion_svc.close_event(event_id, f"dispatcher-{shift}", shift_tag=shift)

    outcomes = _run_concurrent(
        [("甲班", lambda: close_as("甲班")), ("乙班", lambda: close_as("乙班"))]
    )
    by_name = dict(outcomes)
    assert all(kind == "RAISE" and "PeakThresholdRejected" in msg
               for name, (kind, msg) in outcomes), outcomes
    assert "峰值" in by_name["甲班"][1] and "门槛" in by_name["甲班"][1]
    # 事件仍未关，同一箱正式关闭数为 0（不记两次关闭）
    assert excursion_svc.get_item(event_id)["status"] == "未关"
    assert excursion_svc.closed_count(cs08.BAMI) == 0
    with cs08.db.connect() as conn:
        closed_n = conn.execute(
            "SELECT COUNT(*) c FROM excursion WHERE box_code=? AND status='已关'",
            (cs08.BAMI,),
        ).fetchone()["c"]
    assert closed_n == 0
    # 两条违规关闭影子（甲/乙各一）沉进旁路账册，可联查对账
    shadows = bypass_svc.list_shadows(box_code=cs08.BAMI, event_id=event_id)
    assert len(shadows) == 2, shadows
    assert {s["shift_tag"] for s in shadows} == {"甲班", "乙班"}
    assert all(s["action"] == "close_rejected" for s in shadows)
    recon = bypass_svc.reconcile(cs08.BAMI)
    assert recon["official_closed"] == []
    assert len(recon["shadows"]) == 2
    assert recon["reconciled"] is True


def test_c3_two_shifts_concurrent_qualifying_close_exactly_one_succeeds(cs08):
    """达峰事件争用：两班同时关同一事件 → 恰一次成功，关闭数/关闭日志恰为 1。"""
    event_id = cs08.high["id"]

    def close_as(shift):
        return excursion_svc.close_event(event_id, f"dispatcher-{shift}", shift_tag=shift)

    outcomes = _run_concurrent(
        [("甲班", lambda: close_as("甲班")), ("乙班", lambda: close_as("乙班"))]
    )
    ok = [name for name, (kind, _) in outcomes if kind == "OK"]
    raised = [(name, msg) for name, (kind, msg) in outcomes if kind == "RAISE"]
    assert len(ok) == 1, outcomes
    assert len(raised) == 1, outcomes
    loser_msg = raised[0][1]
    assert "EventAlreadyClosed" in loser_msg or "BoxLockBusy" in loser_msg or "已关" in loser_msg
    item = excursion_svc.get_item(event_id)
    assert item["status"] == "已关" and item["closed_at"]
    assert excursion_svc.closed_count(cs08.BAMI_OK) == 1
    with cs08.db.connect() as conn:
        log_n = conn.execute(
            "SELECT COUNT(*) c FROM excursion_close_log WHERE event_id=?", (event_id,)
        ).fetchone()["c"]
        audit_n = conn.execute(
            "SELECT COUNT(*) c FROM audit_trail WHERE entity='excursion' AND entity_id=? AND action='close'",
            (event_id,),
        ).fetchone()["c"]
    assert log_n == 1
    assert audit_n == 1


def test_c4_guardrails_logger_lane_hold_unchanged(cs08):
    """五页核验护栏：记录仪绑箱不改绑、廊道名册不改温区、扣留匣保持原押。"""
    # 记录仪绑箱：BOX-海岚01 仍绑 LOG-9001 且有效
    binds = logger_svc.fetch_by_box("BOX-海岚01") if hasattr(logger_svc, "fetch_by_box") else None
    if binds is None:
        with cs08.db.connect() as conn:
            binds = [dict(r) for r in conn.execute(
                "SELECT * FROM logger_bind WHERE box_code='BOX-海岚01'").fetchall()]
    assert any(b["logger_no"] == "LOG-9001" and b["status"] == "有效" for b in binds)
    # 廊道名册：L-A2 设定温度仍为 -20.0，未被改成温区
    lanes = {l["lane_code"]: l for l in lane_svc.list_items()}
    assert lanes["L-A2"]["temp_set_c"] == pytest.approx(-20.0)
    assert lanes["L-B5"]["temp_set_c"] == pytest.approx(2.0)
    assert lanes["L-D9"]["temp_set_c"] == pytest.approx(-70.0)
    # 扣留匣：BOX-寒汀2 保持原押「扣留中」
    holds = hold_svc.list_items()
    original = [h for h in holds if h["box_code"] == "BOX-寒汀2"]
    assert len(original) == 1
    assert original[0]["status"] == "扣留中"
    assert original[0]["reason"] == "到件温区可疑"
    # 箱号锁是新增能力，不得改变既有扣留状态机
    hold_svc.update_status(original[0]["id"], "扣留中", "guardrail")  # 同态改写合法
    assert hold_svc.get_item(original[0]["id"])["status"] == "扣留中"
