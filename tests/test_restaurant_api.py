"""餐饮/中央厨房 REST 面（deepen-restaurant-chain-template 切片）。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from fd_erp_vertical_api.app import create_app
from fd_erp_vertical_api.cart import CartStore
from fd_erp_vertical_api.config import Settings
from fd_erp_vertical_api.kernel_client import InProcessKernelClient
from fd_erp_vertical_api.pagesets import load_pageset_auth

TENANT = "rest_e2e"
H = {"X-ERP-Tenant": TENANT, "X-ERP-Staff": "chef"}


@pytest.fixture()
def client(tmp_path):
    settings = Settings(tenant_id=TENANT,
                        database_url="postgresql://127.0.0.1:1/none",
                        base_currency="CNY", data_dir=str(tmp_path / "data"),
                        pageset_auth_json=json.dumps(
                            {"restaurant.admin": ["restaurant.read",
                                                  "restaurant.write"]}))
    app = create_app(settings, InProcessKernelClient(settings),
                     pageset_auth=load_pageset_auth(
                         inline_json=settings.pageset_auth_json),
                     cart_store=CartStore())
    return TestClient(app)


def test_recipe_and_work_order(client):
    r = client.post("/erp/restaurant/v1/recipes", headers=H, json={
        "product": "SAUCE-1", "output_qty": "10", "yield_rate": "0.8",
        "components": [{"sku": "RM-1", "qty": "2"}]})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["yieldRate"] == "0.800000"

    r = client.get("/erp/restaurant/v1/recipes/SAUCE-1", headers=H)
    assert r.status_code == 200 and r.json()["data"]["product"] == "SAUCE-1"

    r = client.post("/erp/restaurant/v1/work-orders", headers=H, json={
        "product": "SAUCE-1", "qty": "8", "ref": "WO-1"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["batches"] == "1.000000"
    assert data["requirements"][0]["qty"] == "2.000000"


def test_recipe_requires_yield(client):
    r = client.post("/erp/restaurant/v1/recipes", headers=H, json={
        "product": "SAUCE-1", "output_qty": "10",
        "components": [{"sku": "RM-1", "qty": "2"}]})
    assert r.status_code == 400, r.text
    assert "出成率" in r.json()["error"]["message"]


def test_three_way_match_missing_po_is_404(client):
    r = client.post("/erp/restaurant/v1/procurement/PO-NOPE/three-way-match",
                    headers=H, json={"invoice_lines": []})
    assert r.status_code == 404


def test_labor_shift_roster_and_hours(client):
    s = client.post("/erp/restaurant/v1/labor/shifts", headers=H, json={
        "store": "S1", "name": "早班", "start": "09:00", "end": "17:00"})
    assert s.status_code == 200, s.text
    shift = s.json()["data"]["ref"]
    r = client.post("/erp/restaurant/v1/labor/roster", headers=H, json={
        "store": "S1", "staff": "E1", "date": "2026-11-30", "shift_ref": shift})
    assert r.status_code == 200, r.text
    s2 = client.post("/erp/restaurant/v1/labor/shifts", headers=H, json={
        "store": "S1", "name": "晚班", "start": "16:00", "end": "22:00"})
    r2 = client.post("/erp/restaurant/v1/labor/roster", headers=H, json={
        "store": "S1", "staff": "E1", "date": "2026-11-30",
        "shift_ref": s2.json()["data"]["ref"]})
    assert r2.status_code == 400, r2.text
    h = client.get("/erp/restaurant/v1/labor/hours?store=S1&from=2026-11-30&to=2026-11-30",
                   headers=H)
    assert h.status_code == 200 and h.json()["data"]["total_hours"] == 8.0


def test_membership_stored_value_and_points(client):
    m = client.post("/erp/restaurant/v1/members", headers=H,
                    json={"identifier": "13800000000", "name": "张三"})
    assert m.status_code == 200, m.text
    ref = m.json()["data"]["ref"]
    assert client.post("/erp/restaurant/v1/members", headers=H,
                       json={"identifier": "13800000000"}).json()["data"]["duplicate"] is True
    # 充值必须有外部流水
    assert client.post(f"/erp/restaurant/v1/members/{ref}/stored-value", headers=H,
                       json={"kind": "topup", "amount": "100"}).status_code == 400
    top = client.post(f"/erp/restaurant/v1/members/{ref}/stored-value", headers=H,
                      json={"kind": "topup", "amount": "100",
                            "external_ref": "pay-1", "channel": "wechat"})
    assert top.status_code == 200 and top.json()["data"]["balance"] == "100.00"
    # 余额不足
    assert client.post(f"/erp/restaurant/v1/members/{ref}/stored-value", headers=H,
                       json={"kind": "consume", "amount": "150"}).status_code == 400
    # 积分规则与核销
    rule = client.post("/erp/restaurant/v1/points-rules", headers=H,
                       json={"name": "标准", "rate": "1",
                             "effective_from": "2026-01-01", "source": "policy:v1"})
    assert rule.status_code == 200, rule.text
    assert client.post(f"/erp/restaurant/v1/members/{ref}/points", headers=H,
                       json={"kind": "earned", "points": "100",
                             "reason": "消费"}).status_code == 200
    out = client.post(f"/erp/restaurant/v1/members/{ref}/points", headers=H,
                      json={"kind": "redeemed", "points": "40", "reason": "兑换"})
    assert out.json()["data"]["balance"] == "60"


def test_no_payment_payroll_or_withdrawal_surfaces(client):
    """红线：餐饮面没有付款/算薪/提现路由。"""
    for path in ("/erp/restaurant/v1/procurement/PO-1/pay",
                 "/erp/restaurant/v1/labor/payroll",
                 "/erp/restaurant/v1/members/MEM-1/withdraw"):
        r = client.post(path, headers=H, json={})
        assert r.status_code == 404, (path, r.status_code)


def test_domain_switch_disables_routes(monkeypatch, tmp_path):
    monkeypatch.setenv("RESTAURANT_DISABLED_DOMAINS", "labor_scheduling")
    settings = Settings(tenant_id=TENANT,
                        database_url="postgresql://127.0.0.1:1/none",
                        base_currency="CNY", data_dir=str(tmp_path / "data2"),
                        pageset_auth_json=json.dumps(
                            {"restaurant.admin": ["restaurant.read",
                                                  "restaurant.write"]}))
    app = create_app(settings, InProcessKernelClient(settings),
                     pageset_auth=load_pageset_auth(
                         inline_json=settings.pageset_auth_json),
                     cart_store=CartStore())
    c = TestClient(app)
    r = c.post("/erp/restaurant/v1/labor/shifts", headers=H, json={
        "store": "S1", "name": "早班", "start": "09:00", "end": "17:00"})
    assert r.status_code == 404
    # 其他域仍可用
    r = c.post("/erp/restaurant/v1/recipes", headers=H, json={
        "product": "X", "output_qty": "1", "yield_rate": "1",
        "components": [{"sku": "RM", "qty": "1"}]})
    assert r.status_code == 200
