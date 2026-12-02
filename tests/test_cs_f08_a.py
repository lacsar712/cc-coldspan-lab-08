# -*- coding: utf-8 -*-
"""失败测甲（excursion_svc · 关闭写口）。

验收点：
1. 巴苗托11 峰值未达门槛时，关闭超温事件必须被拒，且拒因含峰值/门槛数字；
2. 被拒后事件仍为「未关」、closed_at 为空，同一箱关闭数不得增加；
3. 峰值仍可回看（get_item / detail / 列表原值不被改写）；
4. 违规关闭的影子同事务双写进中转旁路账册 + 审计外档，可联查对账；
5. 峰值门槛键已记入冷链快照表（含峰值签）；
6. 峰值真正达门槛的事件可以正常关闭，且同一事件不得重复关闭；
7. HTTP 写口同样拒回（400 + 中文拒因），观察员只读 403。

本文件在修复前应整体泛红（新契约函数/表尚不存在，且旧写口不核对峰值）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from services import bypass_svc, excursion_svc, peak_gate  # noqa: E402
from cs08_support import make_test_client  # noqa: E402


def _closed_rows(db, box_code: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM excursion WHERE box_code=? AND status='已关' ORDER BY id",
            (box_code,),
        ).fetchall()
    return [dict(r) for r in rows]


def _close_audit_count(db, event_id: int) -> int:
    with db.connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM audit_trail WHERE entity='excursion' AND entity_id=? AND action IN ('close','status')",
                (event_id,),
            ).fetchone()["c"]
        )


def test_a1_low_peak_close_rejected_with_reason(cs08):
    """峰值 6.2 < 门槛 8.0：close_event 必须抛 PeakThresholdRejected，拒因带数字。"""
    before = excursion_svc.closed_count(cs08.BAMI)
    with pytest.raises(excursion_svc.PeakThresholdRejected) as ei:
        excursion_svc.close_event(cs08.low["id"], "dispatcher", shift_tag="甲班")
    reason = str(ei.value)
    assert "峰值" in reason and "门槛" in reason
    assert "6.2" in reason and "8.0" in reason
    # 决策载荷可机读
    decision = ei.value.decision
    assert decision["allowed"] is False
    assert decision["gate_ok"] is False
    assert decision["peak_c"] == pytest.approx(6.2)
    assert decision["threshold_c"] == pytest.approx(8.0)
    assert decision["gate_key"]


def test_a2_rejected_event_stays_open_and_close_count_not_increased(cs08):
    """拒关后事件灯档仍是未关、closed_at 为空、关闭数不增加。"""
    assert excursion_svc.closed_count(cs08.BAMI) == 0
    with pytest.raises(excursion_svc.PeakThresholdRejected):
        excursion_svc.close_event(cs08.low["id"], "dispatcher", shift_tag="甲班")
    item = excursion_svc.get_item(cs08.low["id"])
    assert item["status"] == "未关"
    assert item["closed_at"] is None
    assert excursion_svc.closed_count(cs08.BAMI) == 0
    assert _closed_rows(cs08.db, cs08.BAMI) == []
    # 旧通用状态写口 update_status('已关') 也必须被同一门槛拦住
    with pytest.raises(excursion_svc.PeakThresholdRejected):
        excursion_svc.update_status(cs08.low["id"], "已关", "dispatcher")
    assert excursion_svc.get_item(cs08.low["id"])["status"] == "未关"
    assert excursion_svc.closed_count(cs08.BAMI) == 0


def test_a3_peak_remains_viewable_after_reject(cs08):
    """峰值不得因拒关被改写，详情口可对门槛。"""
    with pytest.raises(excursion_svc.PeakThresholdRejected):
        excursion_svc.close_event(cs08.low["id"], "dispatcher")
    item = excursion_svc.get_item(cs08.low["id"])
    assert item["peak_c"] == pytest.approx(cs08.low_peak)
    assert item["threshold_c"] == pytest.approx(cs08.threshold)
    detail = excursion_svc.detail_view(cs08.low["id"])
    assert detail["item"]["peak_c"] == pytest.approx(6.2)
    assert detail["gate"]["threshold_c"] == pytest.approx(8.0)
    assert "未达门槛" in detail["gate"]["reason"]
    # 列表里峰值列原样可读
    row = next(r for r in excursion_svc.list_items() if r["id"] == cs08.low["id"])
    assert row["peak_c"] == pytest.approx(6.2)


def test_a4_threshold_key_recorded_in_cold_chain_snapshot(cs08):
    """峰值门槛键记入冷链快照表，带峰值签，拒回刷后状态可查。"""
    with pytest.raises(excursion_svc.PeakThresholdRejected):
        excursion_svc.close_event(cs08.low["id"], "dispatcher")
    snap = peak_gate.get_snapshot_for_event(cs08.low["id"])
    assert snap is not None
    assert snap["box_code"] == cs08.BAMI
    assert snap["gate_key"].startswith("peak-gate:")
    assert snap["threshold_c"] == pytest.approx(8.0)
    assert snap["peak_c"] == pytest.approx(6.2)
    assert len(snap["peak_signature"]) >= 12
    assert snap["refresh_state"] in ("rejected_refreshed", "fresh")


def test_a5_illegal_close_shadow_dual_written_to_bypass_ledger(cs08):
    """违规关闭的影子沉进中转旁路账册；同事务双写审计外档；联查影子对账。"""
    with pytest.raises(excursion_svc.PeakThresholdRejected):
        excursion_svc.close_event(cs08.low["id"], "dispatcher", shift_tag="甲班")
    shadows = bypass_svc.list_shadows(box_code=cs08.BAMI)
    assert len(shadows) == 1
    sh = shadows[0]
    assert sh["event_id"] == cs08.low["id"]
    assert sh["shift_tag"] == "甲班"
    assert sh["action"] == "close_rejected"
    assert sh["peak_c"] == pytest.approx(6.2)
    assert sh["threshold_c"] == pytest.approx(8.0)
    assert sh["peak_signature"]
    assert sh["reject_reason"]
    # 审计外档同事务双写了一条对应轨迹
    with cs08.db.connect() as conn:
        audit = conn.execute(
            "SELECT * FROM audit_trail WHERE entity='excursion_shadow' AND entity_id=?",
            (cs08.low["id"],),
        ).fetchall()
    assert len(audit) == 1
    assert "close_rejected" in audit[0]["action"] or "shadow" in audit[0]["action"]
    # 联查影子对账：正式关闭 0、影子 1、快照签一致
    recon = bypass_svc.reconcile(cs08.BAMI)
    assert recon["official_closed"] == []
    assert len(recon["shadows"]) == 1
    assert recon["snapshot_signature"] == sh["peak_signature"]
    assert recon["reconciled"] is True


def test_a6_peak_met_event_can_close_and_never_twice(cs08):
    """达峰事件允许关闭；关闭数 +1；同一事件再关被拒，不记两次关闭。"""
    result = excursion_svc.close_event(cs08.high["id"], "dispatcher", shift_tag="乙班")
    item = result["item"]
    assert item["status"] == "已关"
    assert item["closed_at"]
    assert result["gate"]["allowed"] is True
    assert excursion_svc.closed_count(cs08.BAMI_OK) == 1
    assert _close_audit_count(cs08.db, cs08.high["id"]) >= 1
    with pytest.raises(excursion_svc.EventAlreadyClosed):
        excursion_svc.close_event(cs08.high["id"], "dispatcher", shift_tag="甲班")
    assert excursion_svc.closed_count(cs08.BAMI_OK) == 1
    # 正式关闭日志唯一约束兜底
    with cs08.db.connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) c FROM excursion_close_log WHERE event_id=?", (cs08.high["id"],)
        ).fetchone()["c"]
    assert n == 1


def test_a7_http_close_endpoint_rejects_low_peak_with_reason(cs08):
    """HTTP 双请求面：登录调度员关低峰事件 → 400 且 detail 为中文拒因；峰值仍可读。"""
    client = make_test_client(cs08)
    with client:
        r = client.post("/api/login", json={"username": "dispatcher", "password": "coldspan"})
        # Litestar 的 @post 默认 201；显式 Response 下各版本表现不一，2xx 即登录成功。
        assert r.status_code in (200, 201), r.text
        r = client.post(
            f"/api/excursions/{cs08.low['id']}/close",
            json={"shift_tag": "甲班"},
        )
        assert r.status_code == 400, r.text
        detail = r.json().get("detail", "")
        assert "峰值" in detail and "门槛" in detail
        g = client.get(f"/api/excursions/{cs08.low['id']}")
        assert g.status_code == 200
        assert g.json()["item"]["peak_c"] == pytest.approx(6.2)
        d = client.get(f"/api/excursions/{cs08.low['id']}/detail")
        assert d.status_code == 200
        assert d.json()["detail"]["gate"]["gate_ok"] is False


def test_a8_observer_cannot_close(cs08):
    """观察员只读：关闭写口 403，且事件未被改动。"""
    client = make_test_client(cs08)
    with client:
        client.post("/api/login", json={"username": "observer", "password": "coldspan"})
        r = client.post(
            f"/api/excursions/{cs08.low['id']}/close", json={"shift_tag": "甲班"}
        )
        assert r.status_code == 403
    assert excursion_svc.get_item(cs08.low["id"])["status"] == "未关"
    assert excursion_svc.closed_count(cs08.BAMI) == 0
