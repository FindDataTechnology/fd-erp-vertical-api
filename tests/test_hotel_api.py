"""酒店预订/房态 REST 面（change: hotel-vertical-end-to-end）。

用真库 + InProcess 内核的夹具：下单会经驱动写一条内核 hotel.booking_recorded，
本文件既验 REST 面，也验「预订成为三面共享的单一内核事实」。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from fd_erp_vertical_api.app import create_app
from fd_erp_vertical_api.cart import CartStore
from fd_erp_vertical_api.config import Settings
from fd_erp_vertical_api.kernel_client import InProcessKernelClient
from fd_erp_vertical_api.pagesets import load_pageset_auth

AUTH = json.dumps({"hotel.ops": ["hotel.read", "hotel.write"]})


@pytest.fixture()
def ctx(reset_db, db_settings, tmp_path):
    s = Settings(tenant_id=db_settings.tenant_id,
                 database_url=db_settings.database_url, base_currency="CNY",
                 data_dir=str(tmp_path / "data"), pageset_auth_json=AUTH)
    kernel = InProcessKernelClient(s)
    app = create_app(s, kernel, pageset_auth=load_pageset_auth(inline_json=AUTH),
                     cart_store=CartStore())
    return TestClient(app), kernel, db_settings.tenant_id


def _H(tenant):
    return {"X-ERP-Tenant": tenant, "X-ERP-Staff": "front"}


def _set_avail(client, h, day, qty=1, room_type="deluxe"):
    r = client.post("/erp/hotel/v1/availability", headers=h,
                    json={"room_type": room_type, "day": day, "qty": qty})
    assert r.status_code == 200, r.text


def _book(client, h, **over):
    body = {"order_ref": "BK-1", "channel": "meituan", "room_type": "deluxe",
            "checkin": "2026-12-01", "checkout": "2026-12-03", "amount": "300",
            "currency": "CNY", "status": "settled", "at": "2026-12-01T00:00:00Z"}
    body.update(over)
    return client.post("/erp/hotel/v1/bookings", headers=h, json=body)


def test_availability_roundtrip(ctx):
    c, _, t = ctx
    h = _H(t)
    _set_avail(c, h, "2026-12-01", qty=5)
    r = c.get("/erp/hotel/v1/availability", headers=h,
              params={"room_type": "deluxe", "day": "2026-12-01"})
    assert r.status_code == 200 and r.json()["data"] == 5


def test_book_returns_payload_and_writes_single_kernel_event(ctx):
    c, kernel, t = ctx
    h = _H(t)
    _set_avail(c, h, "2026-12-01", 2)
    _set_avail(c, h, "2026-12-02", 2)
    r = _book(c, h)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["stable_id"] == f"booking:meituan:{t}:BK-1"
    assert d["event_payload"]["room_nights"] == 2
    # 同一事件落内核（三面共享的单一事实）
    ev = kernel.query_events(event_type="hotel.booking_recorded")
    items = ev.get("items") or []
    assert any(i["stable_id"] == f"booking:meituan:{t}:BK-1"
               and i["payload"]["order_ref"] == "BK-1" for i in items), ev


def test_oversell_is_409(ctx):
    c, _, t = ctx
    h = _H(t)
    _set_avail(c, h, "2026-12-01", 1)
    _set_avail(c, h, "2026-12-02", 1)
    assert _book(c, h, order_ref="A").status_code == 200
    r = _book(c, h, order_ref="B")
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "OVERSELL"


def test_missing_required_attr_is_400(ctx):
    c, _, t = ctx
    h = _H(t)
    _set_avail(c, h, "2026-12-01", 2)
    body = {"order_ref": "X", "channel": "meituan", "room_type": "deluxe",
            "checkin": "2026-12-01", "amount": "300", "currency": "CNY",
            "at": "2026-12-01T00:00:00Z"}  # 缺 checkout
    r = c.post("/erp/hotel/v1/bookings", headers=h, json=body)
    assert r.status_code == 400, r.text
    assert "checkout" in json.dumps(r.json(), ensure_ascii=False)


def test_list_bookings(ctx):
    c, _, t = ctx
    h = _H(t)
    _set_avail(c, h, "2026-12-01", 3)
    _set_avail(c, h, "2026-12-02", 3)
    _book(c, h, order_ref="L1")
    r = c.get("/erp/hotel/v1/bookings", headers=h)
    assert r.status_code == 200 and r.json()["data"][0]["order_ref"] == "L1"


def test_night_audit_returns_three_sections_and_occupancy(ctx):
    c, _, t = ctx
    h = _H(t)
    _set_avail(c, h, "2026-12-01", 2)
    _set_avail(c, h, "2026-12-02", 2)
    _book(c, h, order_ref="NA-1")  # checkin 2026-12-01, 2 nights, amount 300 settled
    r = c.post("/erp/hotel/v1/night-audit", headers=h, json={
        "day": "2026-12-01",
        "pms_rooms_available": 10,
        "settlements": {"meituan": [
            {"id": "s1", "order_id": "NA-1", "amount": "300", "currency": "CNY",
             "status": "settled", "fee": "0"}]}})
    assert r.status_code == 200, r.text
    rep = r.json()["data"]["report"]
    assert rep["flows"]["booking_flow_count"] == 1
    assert rep["diffs"]["diff_count"] == 0
    assert rep["occupancy"]["available"] is True and rep["occupancy"]["rooms_sold"] == 2


def test_booking_emits_marketing_conversion_when_configured(ctx, monkeypatch):
    import http.server
    import threading
    captured = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            captured.append(json.loads(self.rfile.read(n)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"accepted":true}')

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("MARKETING_COLLECT_URL",
                       f"http://127.0.0.1:{srv.server_port}/api/marketing/collect")
    c, _, t = ctx
    h = _H(t)
    _set_avail(c, h, "2026-12-01", 1)
    _set_avail(c, h, "2026-12-02", 1)
    assert _book(c, h, order_ref="MK-1").status_code == 200
    srv.shutdown()
    assert captured and captured[0]["name"] == "booking_converted"
    assert captured[0]["order_ref"] == f"booking:meituan:{t}:MK-1"


def test_booking_works_without_marketing_configured(ctx, monkeypatch):
    monkeypatch.delenv("MARKETING_COLLECT_URL", raising=False)
    c, _, t = ctx
    h = _H(t)
    _set_avail(c, h, "2026-12-01", 1)
    _set_avail(c, h, "2026-12-02", 1)
    assert _book(c, h, order_ref="MK-2").status_code == 200
