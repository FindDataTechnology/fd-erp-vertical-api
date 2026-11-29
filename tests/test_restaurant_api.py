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
