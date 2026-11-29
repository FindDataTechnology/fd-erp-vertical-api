"""餐饮/中央厨房 REST 面（change: deepen-restaurant-chain-template 切片）。

页集 `restaurant.ops`（`restaurant.read` / `restaurant.write`），与 paas registry 同名：
先交付配方、工单与采购三方匹配接口，页面集随后。
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import Depends, Request

from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.procurement_match import three_way_match

from .drivers import Drivers
from .envelope import list_shell, ok_shell
from .errors import ApiError, adapt_exception
from .pagesets import PagesetAuth, require_grant

PAGESET = "restaurant.ops"
STAFF_HEADER = "X-ERP-Staff"


def _domain_of(path: str) -> str:
    if "/labor/" in path:
        return "labor_scheduling"
    if "/procurement/" in path:
        return "procurement"
    if "/recipes" in path or "/work-orders" in path:
        return "central_kitchen"
    if "/members" in path or "/points-rules" in path:
        return "membership"
    return ""


def register_restaurant_face(app, settings, d: Drivers, auth: PagesetAuth) -> None:
    disabled = {x.strip() for x in
                (os.environ.get("RESTAURANT_DISABLED_DOMAINS") or "").split(",")
                if x.strip()}

    def route(grant: str):
        def _dep(request: Request) -> dict[str, Any]:
            request.state.erp_grant = grant
            domain = _domain_of(request.url.path)
            if domain and domain in disabled:
                raise ApiError("NOT_FOUND", "该行业域未启用")
            require_grant(auth, PAGESET, grant)
            staff = request.headers.get(STAFF_HEADER, "").strip()
            if not staff:
                raise ApiError("AUTH_REQUIRED", f"缺少经办人身份头 {STAFF_HEADER}")
            return {"staff": staff}
        return _dep

    def _run(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except TemplateError as exc:
            raise adapt_exception(exc) from exc
        except ValueError as exc:
            raise ApiError("INVALID_ARGUMENT", str(exc)) from exc

    # ---- 中央厨房配方与工单 ----

    @app.post("/erp/restaurant/v1/recipes")
    async def recipe_create(body: dict[str, Any],
                            ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(
            d.manufacturing.register_recipe,
            body.get("product"), body.get("output_qty"),
            body.get("components"), yield_rate=body.get("yield_rate"),
            effective_from=body.get("effective_from"),
            registered_by=ctx["staff"]))

    @app.get("/erp/restaurant/v1/recipes/{product}")
    async def recipe_get(product: str,
                         ctx: dict = Depends(route("restaurant.read"))):
        row = _run(d.manufacturing.bom, product)
        if row is None:
            raise ApiError("NOT_FOUND", f"配方不存在：{product}")
        return ok_shell(row)

    @app.post("/erp/restaurant/v1/work-orders")
    async def work_order_create(body: dict[str, Any],
                                ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(
            d.manufacturing.order, body.get("product"), body.get("qty"),
            ref=body.get("ref"), due_on=body.get("due_on"),
            created_by=ctx["staff"]))

    @app.get("/erp/restaurant/v1/work-orders/{ref}")
    async def work_order_get(ref: str,
                             ctx: dict = Depends(route("restaurant.read"))):
        return ok_shell(_run(d.manufacturing.status, ref))

    # ---- 会员与储值 ----

    @app.post("/erp/restaurant/v1/members")
    async def member_create(body: dict[str, Any],
                            ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(d.membership.create_member,
                             body.get("identifier"), name=body.get("name") or "",
                             tier=body.get("tier") or "", by=ctx["staff"]))

    @app.get("/erp/restaurant/v1/members")
    async def member_list(ctx: dict = Depends(route("restaurant.read"))):
        rows = _run(d.membership.members)
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    @app.get("/erp/restaurant/v1/members/{ref}")
    async def member_get(ref: str,
                         ctx: dict = Depends(route("restaurant.read"))):
        return ok_shell(_run(d.membership.member, ref))

    @app.patch("/erp/restaurant/v1/members/{ref}")
    async def member_revise(ref: str, body: dict[str, Any],
                            ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(d.membership.revise_member, ref, body,
                             by=ctx["staff"]))

    @app.post("/erp/restaurant/v1/members/{ref}/void")
    async def member_void(ref: str, body: dict[str, Any],
                          ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(d.membership.void_member, ref,
                             str(body.get("reason") or ""), by=ctx["staff"]))

    @app.post("/erp/restaurant/v1/members/{ref}/stored-value")
    async def stored_value(ref: str, body: dict[str, Any],
                           ctx: dict = Depends(route("restaurant.write"))):
        kind = str(body.get("kind") or "").strip()
        if kind not in ("topup", "consume", "gift", "adjust"):
            raise ApiError("INVALID_ARGUMENT",
                           "kind 须为 topup/consume/gift/adjust")
        if kind == "topup":
            return ok_shell(_run(d.membership.topup, ref, body.get("amount"),
                                 channel=body.get("channel") or "",
                                 external_ref=body.get("external_ref") or "",
                                 by=ctx["staff"]))
        if kind == "consume":
            return ok_shell(_run(d.membership.consume, ref, body.get("amount"),
                                 note=body.get("note") or "", by=ctx["staff"]))
        if kind == "gift":
            return ok_shell(_run(d.membership.gift, ref, body.get("amount"),
                                 note=body.get("note") or "", by=ctx["staff"]))
        return ok_shell(_run(d.membership.adjust, ref, body.get("amount"),
                             note=body.get("note") or "", by=ctx["staff"]))

    @app.get("/erp/restaurant/v1/members/{ref}/stored-value")
    async def stored_value_history(ref: str,
                                   ctx: dict = Depends(route("restaurant.read"))):
        return ok_shell(_run(d.membership.stored_history, ref))

    @app.post("/erp/restaurant/v1/members/{ref}/points")
    async def points_change(ref: str, body: dict[str, Any],
                            ctx: dict = Depends(route("restaurant.write"))):
        kind = str(body.get("kind") or "").strip()
        if kind == "earned":
            return ok_shell(_run(d.membership.earn_points, ref, body.get("points"),
                                 reason=body.get("reason") or "",
                                 source_ref=body.get("source_ref") or "",
                                 by=ctx["staff"]))
        if kind in ("redeemed", "expired"):
            fn = (d.membership.redeem_points if kind == "redeemed"
                  else d.membership.expire_points)
            return ok_shell(_run(fn, ref, body.get("points"),
                                 reason=body.get("reason") or "", by=ctx["staff"]))
        raise ApiError("INVALID_ARGUMENT", "kind 须为 earned/redeemed/expired")

    @app.get("/erp/restaurant/v1/members/{ref}/points")
    async def points_history(ref: str,
                             ctx: dict = Depends(route("restaurant.read"))):
        return ok_shell(_run(d.membership.points_history, ref))

    @app.post("/erp/restaurant/v1/points-rules")
    async def points_rule_create(body: dict[str, Any],
                                 ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(
            d.membership.create_points_rule, body.get("name"), body.get("rate"),
            effective_from=body.get("effective_from") or "",
            effective_to=body.get("effective_to"),
            source=body.get("source") or "", by=ctx["staff"]))

    @app.get("/erp/restaurant/v1/points-rules")
    async def points_rule_list(ctx: dict = Depends(route("restaurant.read"))):
        rows = _run(d.membership.points_rules)
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    # ---- 排班（工时事实，不算薪）----

    @app.post("/erp/restaurant/v1/labor/shifts")
    async def shift_create(body: dict[str, Any],
                           ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(
            d.labor.create_shift, body.get("store"), body.get("name"),
            body.get("start"), body.get("end"),
            cross_day=bool(body.get("cross_day")), by=ctx["staff"]))

    @app.get("/erp/restaurant/v1/labor/shifts")
    async def shift_list(request: Request,
                         ctx: dict = Depends(route("restaurant.read"))):
        rows = _run(d.labor.shifts, request.query_params.get("store") or "")
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    @app.post("/erp/restaurant/v1/labor/roster")
    async def roster_assign(body: dict[str, Any],
                            ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(
            d.labor.assign, body.get("store"), body.get("staff"),
            body.get("date"), body.get("shift_ref"), by=ctx["staff"]))

    @app.get("/erp/restaurant/v1/labor/roster")
    async def roster_list(request: Request,
                          ctx: dict = Depends(route("restaurant.read"))):
        q = request.query_params
        rows = _run(d.labor.roster, q.get("store") or "",
                    date_from=(q.get("from") or "").strip() or None,
                    date_to=(q.get("to") or "").strip() or None,
                    include_voided=(q.get("include_voided") or "").lower() in ("1", "true"))
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    @app.patch("/erp/restaurant/v1/labor/roster/{ref}")
    async def roster_revise(ref: str, body: dict[str, Any],
                            ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(d.labor.revise, ref, body, by=ctx["staff"]))

    @app.post("/erp/restaurant/v1/labor/roster/{ref}/void")
    async def roster_void(ref: str, body: dict[str, Any],
                          ctx: dict = Depends(route("restaurant.write"))):
        return ok_shell(_run(d.labor.void, ref, str(body.get("reason") or ""),
                             by=ctx["staff"]))

    @app.get("/erp/restaurant/v1/labor/roster/{ref}/history")
    async def roster_history(ref: str,
                             ctx: dict = Depends(route("restaurant.read"))):
        return ok_shell({"ref": ref, "history": _run(d.labor.history, ref)})

    @app.get("/erp/restaurant/v1/labor/hours")
    async def labor_hours(request: Request,
                          ctx: dict = Depends(route("restaurant.read"))):
        q = request.query_params
        return ok_shell(_run(
            d.labor.hours, q.get("store") or "",
            date_from=q.get("from") or "", date_to=q.get("to") or "",
            staff=(q.get("staff") or "").strip() or None))

    # ---- 采购三方匹配（只读）----

    @app.post("/erp/restaurant/v1/procurement/{po_ref}/three-way-match")
    async def procurement_match(po_ref: str, body: dict[str, Any],
                                ctx: dict = Depends(route("restaurant.read"))):
        po = _run(d.procurement.purchase_order, po_ref)
        po_lines = list((po.get("payload") or {}).get("lines") or [])
        received = _run(d.procurement.received_lines, po_ref)
        invoice = body.get("invoice_lines")
        if not isinstance(invoice, list):
            raise ApiError("INVALID_ARGUMENT", "invoice_lines 须为数组")
        return ok_shell(_run(three_way_match, po_lines, received, invoice))
