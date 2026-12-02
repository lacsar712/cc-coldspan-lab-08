# -*- coding: utf-8 -*-
"""JSON API routes for 冷链跨段."""
from __future__ import annotations

from typing import Any, Callable

from litestar import Request, Response, get, post
from litestar.exceptions import HTTPException

from auth import can_write
from services import (
    bypass_svc,
    excursion_svc,
    hold_svc,
    intake_svc,
    lane_svc,
    logger_svc,
    release_svc,
    seal_svc,
    survey_svc,
)
from services import linkage
from services.policy import policy_bundle
from session_util import clear_session_cookie, read_session, set_session_cookie


def _user(request: Request) -> dict[str, Any]:
    u = read_session(request).get("user")
    if not u:
        raise HTTPException(status_code=401, detail="未登录")
    return u


def _require_write(request: Request) -> dict[str, Any]:
    u = _user(request)
    if not can_write(u.get("role", "")):
        raise HTTPException(status_code=403, detail="观察员只读")
    return u


@get("/api/session")
async def api_session(request: Request) -> dict[str, Any]:
    u = read_session(request).get("user")
    if not u:
        return {"ok": False}
    return {"ok": True, "user": u, "can_write": can_write(u.get("role", ""))}


@post("/api/login")
async def api_login(data: dict[str, Any]) -> Response:
    from auth import verify

    u = verify(str(data.get("username") or ""), str(data.get("password") or ""))
    if not u:
        raise HTTPException(status_code=400, detail="账号或密码错误")
    body = {"ok": True, "user": u, "can_write": can_write(u["role"])}
    resp = Response(content=body, media_type="application/json")
    set_session_cookie(resp, {"user": u})
    return resp


@post("/api/logout")
async def api_logout() -> Response:
    resp = Response(content={"ok": True}, media_type="application/json")
    clear_session_cookie(resp)
    return resp


@get("/api/box/{box_code:str}/cross")
async def api_box_cross(request: Request, box_code: str) -> dict[str, Any]:
    _user(request)
    return {
        "notes": intake_svc.cross_check_notes(box_code),
        "snapshot": linkage.snapshot_box(box_code),
        "handoff": linkage.handoff_readiness(box_code),
    }


@get("/api/linkage/overview")
async def api_linkage_overview(request: Request) -> dict[str, Any]:
    _user(request)
    return linkage.lab_overview()


@get("/api/policy")
async def api_policy(request: Request) -> dict[str, Any]:
    _user(request)
    return policy_bundle()


@get("/api/health")
async def api_health(request: Request) -> dict[str, Any]:
    from db import health_snapshot, recent_audit

    _user(request)
    snap = health_snapshot()
    snap["recent_audit"] = recent_audit(12)
    return snap


@post("/api/linkage/evaluate")
async def api_linkage_evaluate(request: Request, data: dict[str, Any]) -> dict[str, Any]:
    _user(request)
    box = str(data.get("box_code") or "").strip()
    lane = str(data.get("lane_code") or "").strip() or None
    if not box:
        raise HTTPException(status_code=400, detail="箱号不能为空")
    return {
        "box_code": box,
        "lane_code": lane,
        "blockers": linkage.explain_blockers(box, lane),
        "snapshot": linkage.snapshot_box(box),
        "handoff": linkage.handoff_readiness(box),
        "formal_ok": linkage.can_issue_formal(box),
        "policy": policy_bundle(),
    }


# ---------------------------------------------------------------------------
# coldspan-08：峰门槛未达仍关事件 · 专属读/写口
# ---------------------------------------------------------------------------


@post("/api/excursions/{item_id:int}/close", name="close_excursion_cs08")
async def api_excursion_close(
    request: Request, item_id: int, data: dict[str, Any]
) -> dict[str, Any]:
    """事件席关闭口：箱号锁 + 峰值门槛核对；未达门槛 400 且返回中文拒因。"""
    u = _require_write(request)
    shift_tag = str((data or {}).get("shift_tag") or "").strip() or None
    try:
        result = excursion_svc.close_event(
            item_id, u["username"], shift_tag=shift_tag
        )
    except ValueError as e:
        # PeakThresholdRejected / EventAlreadyClosed / BoxLockBusy 均为 ValueError 子类，
        # detail 即事件列表/flash 可读的中文拒因。
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"item": result["item"], "gate": result["gate"]}


@get("/api/excursions/{item_id:int}/detail", name="excursion_detail_cs08")
async def api_excursion_detail(request: Request, item_id: int) -> dict[str, Any]:
    """事件详情：峰值对门槛、快照键、旁路影子、派生灯。"""
    _user(request)
    detail = excursion_svc.detail_view(item_id)
    if not detail:
        raise HTTPException(status_code=404, detail="记录不存在")
    return {"detail": detail}


@get("/api/excursions/read-set", name="excursion_read_set_cs08")
async def api_excursion_read_set(request: Request) -> dict[str, Any]:
    """事件读集合按被选边拆开：已核验关闭 / 假关 / 未关。"""
    _user(request)
    return excursion_svc.read_split()


@get("/api/surveys/event-lights", name="survey_event_lights_cs08")
async def api_survey_event_lights(request: Request) -> dict[str, Any]:
    """survey_svc 事件灯读口：快照门槛键 + 旁路指纹集峰值签。"""
    _user(request)
    return {"lights": survey_svc.event_lights()}


@get("/api/cs08/reconcile/{box_code:str}", name="cs08_shadow_reconcile")
async def api_cs08_reconcile(request: Request, box_code: str) -> dict[str, Any]:
    """同事务双写联查影子对账（race_cs_08 脚本与事件席核验共用）。"""
    _user(request)
    return {
        "box_code": box_code,
        "reconcile": bypass_svc.reconcile(box_code),
        "light": survey_svc.event_light_for_box(box_code),
    }


def _bind_crud(svc: Any, prefix: str, tag: str) -> list[Callable[..., Any]]:
    @get(prefix, name=f"list_{tag}")
    async def list_items(request: Request) -> dict[str, Any]:
        _user(request)
        return {"items": svc.list_items(), "page": svc.describe_for_page()}

    @get(prefix + "/summary", name=f"summary_{tag}")
    async def summary(request: Request) -> dict[str, Any]:
        _user(request)
        return svc.summarize()

    @get(prefix + "/risks", name=f"risks_{tag}")
    async def risks(request: Request) -> dict[str, Any]:
        _user(request)
        return {
            "risks": svc.list_open_risks(),
            "checklists": [getattr(svc, f"checklist_item_{i:02d}")() for i in range(1, 12)],
        }

    @get(prefix + "/{item_id:int}", name=f"get_{tag}")
    async def get_one(request: Request, item_id: int) -> dict[str, Any]:
        _user(request)
        item = svc.get_item(item_id)
        if not item:
            raise HTTPException(status_code=404, detail="记录不存在")
        return {"item": item}

    @post(prefix, name=f"create_{tag}")
    async def create(request: Request, data: dict[str, Any]) -> dict[str, Any]:
        u = _require_write(request)
        try:
            item = svc.create_item(data, u["username"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"item": item}

    @post(prefix + "/{item_id:int}/status", name=f"status_{tag}")
    async def set_status(request: Request, item_id: int, data: dict[str, Any]) -> dict[str, Any]:
        u = _require_write(request)
        try:
            item = svc.update_status(item_id, str(data.get("status") or ""), u["username"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"item": item}

    @get(prefix + "/search", name=f"search_{tag}")
    async def search(request: Request) -> dict[str, Any]:
        _user(request)
        kw = str(request.query_params.get("q") or "")
        return {"items": svc.search_keyword(kw), "q": kw}

    return [list_items, summary, risks, get_one, create, set_status, search]


API_HANDLERS: list[Any] = [
    api_session,
    api_login,
    api_logout,
    api_box_cross,
    api_linkage_overview,
    api_policy,
    api_health,
    api_linkage_evaluate,
    api_excursion_close,
    api_excursion_detail,
    api_excursion_read_set,
    api_survey_event_lights,
    api_cs08_reconcile,
    *_bind_crud(lane_svc, "/api/lanes", "lanes"),
    *_bind_crud(intake_svc, "/api/intake", "intake"),
    *_bind_crud(logger_svc, "/api/loggers", "loggers"),
    *_bind_crud(excursion_svc, "/api/excursions", "excursions"),
    *_bind_crud(hold_svc, "/api/holds", "holds"),
    *_bind_crud(release_svc, "/api/releases", "releases"),
    *_bind_crud(seal_svc, "/api/seals", "seals"),
    *_bind_crud(survey_svc, "/api/surveys", "surveys"),
]
