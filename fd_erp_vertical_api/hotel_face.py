"""酒店预订/房态 REST 面（change: hotel-vertical-end-to-end）。

页集 `hotel.ops`（grant `hotel.read` / `hotel.write`），与 paas registry 同名。
驱动为模板层 `HotelOps`：下单走画像校验 + 房态占房（超售整单拒），并生产
`hotel.booking_recorded` 事件载荷（三面共享单一订单事实）。

只读滩头：本面不代收资金、不落账（夜审核对条目走确认门）。房态/预订为进程内台账
（重启丢失，属演示级；持久化留后续 change）。
"""
from __future__ import annotations

from typing import Any

from fastapi import Depends, Request

from fd_erp_vertical_templates.errors import TemplateError

from .drivers import Drivers
from .envelope import list_shell, ok_shell
from .errors import ApiError, adapt_exception
from .pagesets import PagesetAuth, require_grant

PAGESET = "hotel.ops"
STAFF_HEADER = "X-ERP-Staff"


def register_hotel_face(app, settings, d: Drivers, auth: PagesetAuth) -> None:
    def route(grant: str):
        def _dep(request: Request) -> dict[str, Any]:
            request.state.erp_grant = grant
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

    # ---- 房态 ----

    @app.post("/erp/hotel/v1/availability")
    async def set_availability(body: dict[str, Any],
                               ctx: dict = Depends(route("hotel.write"))):
        return ok_shell(_run(
            d.hotel.set_availability, body.get("room_type"), body.get("day"),
            int(body.get("qty") or 0), by=ctx["staff"]))

    @app.get("/erp/hotel/v1/availability")
    async def get_availability(request: Request,
                               ctx: dict = Depends(route("hotel.read"))):
        q = request.query_params
        return ok_shell(_run(d.hotel.available, q.get("room_type") or "",
                             q.get("day") or ""))

    # ---- 预订 ----

    @app.post("/erp/hotel/v1/bookings")
    async def create_booking(body: dict[str, Any],
                             ctx: dict = Depends(route("hotel.write"))):
        return ok_shell(_run(
            d.hotel.book,
            order_ref=str(body.get("order_ref") or ""),
            channel=str(body.get("channel") or ""),
            room_type=str(body.get("room_type") or ""),
            checkin=str(body.get("checkin") or ""),
            checkout=str(body.get("checkout") or ""),
            amount=str(body.get("amount") or ""),
            currency=str(body.get("currency") or ""),
            status=str(body.get("status") or "confirmed"),
            ancillary_revenue=str(body.get("ancillary_revenue") or "0"),
            guest_ref=body.get("guest_ref"),
            at=str(body.get("at") or ""),
            by=ctx["staff"]))

    @app.get("/erp/hotel/v1/bookings")
    async def list_bookings(ctx: dict = Depends(route("hotel.read"))):
        rows = _run(d.hotel.bookings)
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})
