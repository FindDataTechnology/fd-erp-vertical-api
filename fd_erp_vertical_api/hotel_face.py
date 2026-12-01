"""酒店预订/房态 REST 面（change: hotel-vertical-end-to-end）。

页集 `hotel.ops`（grant `hotel.read` / `hotel.write`），与 paas registry 同名。
驱动为模板层 `HotelOps`：下单走画像校验 + 房态占房（超售整单拒），并生产
`hotel.booking_recorded` 事件载荷（三面共享单一订单事实）。

只读滩头：本面不代收资金、不落账（夜审核对条目走确认门）。房态/预订为进程内台账
（重启丢失，属演示级；持久化留后续 change）。
"""
from __future__ import annotations

import hashlib
import json
import os
import urllib.request
from typing import Any

from fastapi import Depends, Request

from fd_erp_vertical_templates.connectors.hotel import PmsRoomAdapter
from fd_erp_vertical_templates.connectors.payments import PaymentChannelAdapter
from fd_erp_vertical_templates.errors import TemplateError

from .drivers import Drivers
from .envelope import list_shell, ok_shell
from .errors import ApiError, adapt_exception
from .pagesets import PagesetAuth, require_grant

PAGESET = "hotel.ops"
STAFF_HEADER = "X-ERP-Staff"


def emit_booking_converted(stable_id: str) -> bool:
    """预订成交转化：把 hotel.booking_recorded 的 stable_id 作为 order_ref 推给营销
    采集端点（MARKETING_COLLECT_URL）。**默认关闭**（未配置即不发=ships-dark）；
    失败吞掉不阻断下单（转化埋点是旁路事实，不是下单前置）。返回是否已投递。"""
    url = os.environ.get("MARKETING_COLLECT_URL", "").strip()
    if not url or not stable_id:
        return False
    try:
        body = json.dumps({"name": "booking_converted", "order_ref": stable_id,
                           "source": "erp-hotel"}).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).close()
        return True
    except Exception:  # noqa: BLE001 — 旁路事实投递失败不阻断下单
        return False


class _DictChannel(PaymentChannelAdapter):
    """请求体提供的结算流（导出文件语义）：夜审可对账，无需真实连接器即可出当日报告。"""

    def __init__(self, channel: str, rows: list[dict[str, Any]]):
        self.channel = channel
        self._rows = rows

    def read_settlements(self, store_id: str, day: str) -> list[dict[str, Any]]:
        out = []
        for r in self._rows:
            rid = str(r.get("id") or "")
            out.append({
                "stable_id": hashlib.sha1(f"{store_id}|{self.channel}|{rid}".encode()).hexdigest(),
                "amount": str(r.get("amount") or "0"),
                "currency": str(r.get("currency") or "CNY"),
                "status": str(r.get("status") or "settled"),
                "occurred_at": r.get("occurred_at") or f"{day}T00:00:00",
                "source_ref": f"pay:{self.channel}:{store_id}:{rid}",
                "raw": dict(r, channel=self.channel)})
        return out

    def describe(self) -> dict[str, Any]:
        return {"adapter": "payment-channel", "channel": self.channel, "writes_external": False}


class _DictPms(PmsRoomAdapter):
    def __init__(self, rooms_available: int, by_room_type: dict[str, int]):
        self._a = int(rooms_available)
        self._by = by_room_type

    def read_room_state(self, hotel_id: str, day: str) -> dict[str, Any]:
        return {"rooms_available": self._a, "by_room_type": dict(self._by), "day": day}

    def describe(self) -> dict[str, Any]:
        return {"adapter": "pms", "vendor": "request-body", "writes_external": False}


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
        booking = _run(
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
            by=ctx["staff"])
        # 营销转化旁路（默认关闭）：booking_converted 以 stable_id 为 order_ref。
        emit_booking_converted(booking.get("stable_id", ""))
        return ok_shell(booking)

    @app.get("/erp/hotel/v1/bookings")
    async def list_bookings(ctx: dict = Depends(route("hotel.read"))):
        rows = _run(d.hotel.bookings)
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    # ---- 夜审（预订流 ↔ 渠道结算 ↔ 房态 四方对齐 + 出租率）----

    @app.post("/erp/hotel/v1/night-audit")
    async def night_audit(body: dict[str, Any],
                          ctx: dict = Depends(route("hotel.read"))):
        day = str(body.get("day") or "").strip()
        if not day:
            raise ApiError("INVALID_ARGUMENT", "缺营业日 day")
        raw_settlements = body.get("settlements") or {}
        channels = {str(ch): _DictChannel(str(ch), list(rows or []))
                    for ch, rows in raw_settlements.items()}
        pms = None
        if body.get("pms_rooms_available") is not None:
            pms = _DictPms(int(body["pms_rooms_available"]),
                           body.get("pms_by_room_type") or {})
        return ok_shell(_run(d.hotel.nightly_close, day,
                             channel_adapters=channels, pms_adapter=pms))
