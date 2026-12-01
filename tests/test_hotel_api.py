"""酒店预订/房态 REST 面（change: hotel-vertical-end-to-end）。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from fd_erp_vertical_api.app import create_app
from fd_erp_vertical_api.cart import CartStore
from fd_erp_vertical_api.config import Settings
from fd_erp_vertical_api.kernel_client import InProcessKernelClient
from fd_erp_vertical_api.pagesets import load_pageset_auth

TENANT = "hotel_e2e"
H = {"X-ERP-Tenant": TENANT, "X-ERP-Staff": "front"}
AUTH = json.dumps({"hotel.ops": ["hotel.read", "hotel.write"]})


@pytest.fixture()
def client(tmp_path):
    settings = Settings(tenant_id=TENANT,
                        database_url="postgresql://127.0.0.1:1/none",
                        base_currency="CNY", data_dir=str(tmp_path / "data"),
                        pageset_auth_json=AUTH)
    app = create_app(settings, InProcessKernelClient(settings),
                     pageset_auth=load_pageset_auth(inline_json=AUTH),
                     cart_store=CartStore())
    return TestClient(app)


def _set_avail(client, room_type, day, qty):
    r = client.post("/erp/hotel/v1/availability", headers=H,
                    json={"room_type": room_type, "day": day, "qty": qty})
    assert r.status_code == 200, r.text
    return r


def _book(client, **over):
    body = {"order_ref": "BK-1", "channel": "meituan", "room_type": "deluxe",
            "checkin": "2026-12-01", "checkout": "2026-12-03", "amount": "300",
            "currency": "CNY", "status": "settled", "at": "2026-12-01T00:00:00Z"}
    body.update(over)
    return client.post("/erp/hotel/v1/bookings", headers=H, json=body)


def test_availability_roundtrip(client):
    _set_avail(client, "deluxe", "2026-12-01", 5)
    r = client.get("/erp/hotel/v1/availability",
                   headers=H, params={"room_type": "deluxe", "day": "2026-12-01"})
    assert r.status_code == 200 and r.json()["data"] == 5


def test_book_returns_single_event_payload(client):
    _set_avail(client, "deluxe", "2026-12-01", 2)
    _set_avail(client, "deluxe", "2026-12-02", 2)
    r = _book(client)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["stable_id"] == "booking:meituan:hotel_e2e:BK-1"
    payload = d["event_payload"]
    assert payload["room_nights"] == 2 and payload["order_ref"] == "BK-1"
    # 占房后剩余减少
    r2 = client.get("/erp/hotel/v1/availability",
                    headers=H, params={"room_type": "deluxe", "day": "2026-12-01"})
    assert r2.json()["data"] == 1


def test_oversell_is_409(client):
    _set_avail(client, "deluxe", "2026-12-01", 1)
    _set_avail(client, "deluxe", "2026-12-02", 1)
    assert _book(client, order_ref="A").status_code == 200
    r = _book(client, order_ref="B")
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "OVERSELL"


def test_missing_required_attr_is_400(client):
    _set_avail(client, "deluxe", "2026-12-01", 2)
    body = {"order_ref": "X", "channel": "meituan", "room_type": "deluxe",
            "checkin": "2026-12-01", "amount": "300", "currency": "CNY",
            "at": "2026-12-01T00:00:00Z"}  # 缺 checkout
    r = client.post("/erp/hotel/v1/bookings", headers=H, json=body)
    assert r.status_code == 400, r.text
    assert "checkout" in json.dumps(r.json(), ensure_ascii=False)


def test_list_bookings(client):
    _set_avail(client, "deluxe", "2026-12-01", 3)
    _set_avail(client, "deluxe", "2026-12-02", 3)
    _book(client, order_ref="L1")
    r = client.get("/erp/hotel/v1/bookings", headers=H)
    assert r.status_code == 200
    assert r.json()["data"] and r.json()["data"][0]["order_ref"] == "L1"
