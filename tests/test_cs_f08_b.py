# -*- coding: utf-8 -*-
"""失败测乙（survey_svc · 事件灯）。

验收点：
1. 巴苗托11 低峰事件的事件灯不得被标成「已关闭」假绿；
2. 即便事件档被旧路径/直写强行改成 status=已关（假关已发生），
   survey_svc 的事件灯改读冷链快照正式峰值键 + 旁路指纹集峰值签，
   仍须判为「假关·未达门槛」红灯，而不是 st-ok 绿；
3. 事件读集合按被选边拆开：假关行进入 false_closed，从 closed_verified 退出；
4. 达峰且正式关闭的箱，事件灯才允许是已关绿；
5. /api/surveys/event-lights 读口与前端 surveys 页接线存在；
6. 交班贯验本身不被借机关双绿（survey 写口状态机不变）。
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

from services import excursion_svc, survey_svc  # noqa: E402
from cs08_support import BAMI, make_test_client  # noqa: E402

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


def test_b1_survey_light_for_low_peak_is_not_closed_green(cs08):
    """低峰未关：事件灯是未关/未达门槛态，绝不是已关绿灯。"""
    lamp = survey_svc.event_light_for_box(cs08.BAMI)
    assert lamp["box_code"] == cs08.BAMI
    assert lamp["closed"] is False
    assert lamp["false_closed"] is False
    assert lamp["gate_ok"] is False
    assert lamp["tone"] != "st-ok"
    assert "未达门槛" in lamp["reason"]
    assert lamp["peak_c"] == pytest.approx(6.2)
    assert lamp["threshold_c"] == pytest.approx(8.0)
    assert lamp["gate_key"]


def test_b2_survey_light_catches_forced_false_close_via_bypass_fingerprint(cs08):
    """模拟旧缺陷：事件行被直接写成已关（列表假关）。

    survey_svc 的事件灯不得盲信 status，须凭快照门槛键与旁路指纹集峰值签
    把它判成假关红灯；先制造一次被拒的违规关闭以沉淀旁路指纹签。
    """
    with pytest.raises(excursion_svc.PeakThresholdRejected):
        excursion_svc.close_event(cs08.low["id"], "dispatcher", shift_tag="甲班")

    # 绕过写口直接把事件档改成已关（等价于旧版本留下的假关记录）
    with cs08.db.connect() as conn:
        conn.execute(
            "UPDATE excursion SET status='已关', closed_at=?, updated_at=? WHERE id=?",
            ("2026-12-02T00:00:00Z", "2026-12-02T00:00:00Z", cs08.low["id"]),
        )
        conn.commit()

    lamp = survey_svc.event_light_for_box(cs08.BAMI)
    assert lamp["status"] == "已关"  # 事件档字面状态确实是已关
    assert lamp["closed"] is False  # 但事件灯不认这个假关
    assert lamp["false_closed"] is True
    assert lamp["tone"] == "st-bad"
    assert "假关" in lamp["lamp"] or "未达门槛" in lamp["reason"]
    # 旁路指纹集峰值签被事件札读取并对得上
    assert lamp["bypass_signatures"], "事件札须改读旁路指纹集峰值签"
    assert lamp["signature_matched"] is True
    assert lamp["peak_signature"] in lamp["bypass_signatures"] or lamp["signature_matched"]


def test_b3_read_set_split_by_side_and_false_close_exits_closed_list(cs08):
    """敲定工程形态后，事件读集合按被选边拆开：假关退出已关集合。"""
    with cs08.db.connect() as conn:
        conn.execute(
            "UPDATE excursion SET status='已关', closed_at=?, updated_at=? WHERE id=?",
            ("2026-12-02T00:00:00Z", "2026-12-02T00:00:00Z", cs08.low["id"]),
        )
        conn.commit()

    read_set = excursion_svc.read_split()
    false_ids = {r["id"] for r in read_set["false_closed"]}
    closed_ids = {r["id"] for r in read_set["closed_verified"]}
    open_ids = {r["id"] for r in read_set["open_gated"]}
    assert cs08.low["id"] in false_ids
    assert cs08.low["id"] not in closed_ids
    assert cs08.low["id"] not in open_ids
    row = next(r for r in read_set["items"] if r["id"] == cs08.low["id"])
    assert row["false_closed"] is True
    assert row["light_tone"] == "st-bad"
    assert row["event_light"] != "已关"


def test_b4_light_green_only_after_verified_peak_met_close(cs08):
    """达峰事件经正式写口关闭后，survey 事件灯才给已关绿。"""
    excursion_svc.close_event(cs08.high["id"], "dispatcher", shift_tag="乙班")
    lamp = survey_svc.event_light_for_box(cs08.BAMI_OK)
    assert lamp["closed"] is True
    assert lamp["false_closed"] is False
    assert lamp["gate_ok"] is True
    assert lamp["tone"] == "st-ok"
    assert lamp["lamp"] == "已关"
    lights = {l["box_code"]: l for l in survey_svc.event_lights()}
    assert lights[cs08.BAMI_OK]["tone"] == "st-ok"


def test_b5_event_lights_api_endpoint(cs08):
    """survey 读口 HTTP 暴露事件灯集合。"""
    client = make_test_client(cs08)
    with client:
        client.post("/api/login", json={"username": "dispatcher", "password": "coldspan"})
        r = client.get("/api/surveys/event-lights")
        assert r.status_code == 200, r.text
        lights = r.json()["lights"]
        by_box = {l["box_code"]: l for l in lights}
        assert BAMI in by_box
        assert by_box[BAMI]["closed"] is False
        assert by_box[BAMI]["tone"] != "st-ok"


def test_b6_frontend_surveys_and_excursions_wire_event_lamp():
    """页面接线：surveys 页读取事件灯读口；excursions 页用派生灯而非裸状态绿徽。"""
    surveys_js = (FRONTEND / "js" / "pages" / "surveys.js").read_text(encoding="utf-8")
    assert "event-lights" in surveys_js
    excursions_js = (FRONTEND / "js" / "pages" / "excursions.js").read_text(encoding="utf-8")
    assert "event_light" in excursions_js or "event-lights" in excursions_js
    surveys_html = (FRONTEND / "surveys.html").read_text(encoding="utf-8")
    assert "survey-lights-out" in surveys_html
    excursions_html = (FRONTEND / "excursions.html").read_text(encoding="utf-8")
    assert "exc-detail-out" in excursions_html


def test_b7_handoff_survey_write_state_machine_unchanged(cs08):
    """交班贯验写口不得被借机关双绿：不存在的贯验单仍报错；巴苗托11 不被自动造贯验绿。"""
    with pytest.raises(ValueError):
        survey_svc.update_status(999999, "已贯验", "dispatcher")
    assert all(r["box_code"] != cs08.BAMI for r in survey_svc.list_items())
    # 非法贯验状态仍被策略拒绝
    sv = survey_svc.create_item(
        {"survey_no": "SV-CS08-BAMI", "box_code": cs08.BAMI, "kit_light": "未齐", "status": "待贯验"},
        "dispatcher",
    )
    with pytest.raises(ValueError):
        survey_svc.update_status(sv["id"], "乱写状态", "dispatcher")
    assert survey_svc.get_item(sv["id"])["status"] == "待贯验"
