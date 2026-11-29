"""农业溯源 REST 面（change: add-agriculture-traceability-vertical P0）。"""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from fd_erp_vertical_api.app import create_app
from fd_erp_vertical_api.cart import CartStore
from fd_erp_vertical_api.config import Settings
from fd_erp_vertical_api.kernel_client import InProcessKernelClient
from fd_erp_vertical_api.pagesets import load_pageset_auth

TENANT = "agri_e2e"
H = {"X-ERP-Tenant": TENANT, "X-ERP-Staff": "ops"}


@pytest.fixture()
def client(tmp_path):
    settings = Settings(tenant_id=TENANT,
                        database_url="postgresql://127.0.0.1:1/none",
                        base_currency="CNY", data_dir=str(tmp_path / "data"),
                        pageset_auth_json=json.dumps(
                            {"agriculture.admin": ["agri.read", "agri.write"]}))
    app = create_app(settings, InProcessKernelClient(settings),
                     pageset_auth=load_pageset_auth(
                         inline_json=settings.pageset_auth_json),
                     cart_store=CartStore())
    return TestClient(app)


def _post(client, path, body):
    r = client.post(path, headers=H, json=body)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_full_trace_flow(client):
    base = _post(client, "/erp/agriculture/v1/master/base",
                 {"name": "示范农场", "manager": "张三",
                  "contact": "13800000000"})["ref"]
    plot = _post(client, "/erp/agriculture/v1/master/plot",
                 {"base": base, "code": "A1"})["ref"]
    crop = _post(client, "/erp/agriculture/v1/master/crop",
                 {"name": "苦瓜"})["ref"]
    pest = _post(client, "/erp/agriculture/v1/master/input",
                 {"name": "甲维盐", "kind": "pesticide",
                  "registration_no": "PD-1", "interval_days": "7"})["ref"]

    _post(client, "/erp/agriculture/v1/operations",
          {"kind": "sow", "date": "2026-11-01", "plot": plot,
           "crop": crop, "qty": "10", "person": "张三"})
    _post(client, "/erp/agriculture/v1/operations",
          {"kind": "spray", "date": "2026-11-10", "plot": plot,
           "input": pest, "dilution": "1:1000", "person": "张三"})
    r = client.post("/erp/agriculture/v1/operations", headers=H, json={
        "kind": "harvest", "date": "2026-11-13", "plot": plot,
        "crop": crop, "qty": "5", "person": "张三"})
    assert r.status_code == 400, r.text
    assert "安全间隔期" in r.json()["error"]["message"]

    batch = _post(client, "/erp/agriculture/v1/batches",
                  {"plot": plot, "crop": crop,
                   "start": "2026-11-01", "end": "2026-11-30"})
    token = batch["payload"]["public_token"]
    # 修订轨迹：改前/改后可见
    ops = client.get("/erp/agriculture/v1/operations", headers=H).json()["data"]
    op_ref = ops[0]["ref"]
    r = client.patch(f"/erp/agriculture/v1/operations/{op_ref}", headers=H,
                     json={"qty": "11"})
    assert r.status_code == 200, r.text
    hist = client.get(f"/erp/agriculture/v1/operations/{op_ref}/history",
                      headers=H).json()["data"]["history"]
    assert hist[-1]["changes"]["qty"] == {"before": "10", "after": "11"}
    # 按地块导出
    r = client.get(f"/erp/agriculture/v1/operations.xlsx?plot={plot}", headers=H)
    if r.status_code != 501:
        assert r.status_code == 200 and r.content[:2] == b"PK"

    # 匿名页：不带任何租户/身份头
    r = client.get(f"/shop/{TENANT}/trace/{token}")
    assert r.status_code == 200
    assert "示范农场" in r.text and "批次" in r.text
    r = client.get(f"/shop/{TENANT}/trace/{token}.json")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"batch", "product", "origin", "grower", "contact",
                         "timeline", "compliance"}
    assert body["origin"] == "示范农场"

    # 错租户 / 猜令牌 → 同一 404
    assert client.get(f"/shop/other/trace/{token}").status_code == 404
    assert client.get(f"/shop/{TENANT}/trace/guess").status_code == 404

    # 作废批次后令牌失效
    _post(client, f"/erp/agriculture/v1/batches/{batch['ref']}/void",
          {"reason": "测试"})
    assert client.get(f"/shop/{TENANT}/trace/{token}").status_code == 404


def test_reminders_endpoint(client):
    base = _post(client, "/erp/agriculture/v1/master/base", {"name": "农场"})["ref"]
    plot = _post(client, "/erp/agriculture/v1/master/plot",
                 {"base": base, "code": "A1"})["ref"]
    pest = _post(client, "/erp/agriculture/v1/master/input",
                 {"name": "甲维盐", "kind": "pesticide",
                  "registration_no": "PD-1", "interval_days": "7"})["ref"]
    sprayed = (date.today() - timedelta(days=5)).isoformat()
    _post(client, "/erp/agriculture/v1/operations",
          {"kind": "spray", "date": sprayed, "plot": plot,
           "input": pest, "dilution": "1:1000", "person": "张三"})
    r = client.get("/erp/agriculture/v1/reminders?days=3", headers=H)
    assert r.status_code == 200, r.text
    rows = r.json()["data"]
    assert rows and rows[0]["status"] == "imminent"


def test_export_and_qr(client):
    base = _post(client, "/erp/agriculture/v1/master/base", {"name": "农场"})["ref"]
    plot = _post(client, "/erp/agriculture/v1/master/plot",
                 {"base": base, "code": "A1"})["ref"]
    crop = _post(client, "/erp/agriculture/v1/master/crop", {"name": "苦瓜"})["ref"]
    _post(client, "/erp/agriculture/v1/operations",
          {"kind": "sow", "date": "2026-11-01", "plot": plot,
           "crop": crop, "qty": "10", "person": "张三"})
    batch = _post(client, "/erp/agriculture/v1/batches",
                  {"plot": plot, "crop": crop,
                   "start": "2026-11-01", "end": "2026-11-30"})
    r = client.get(f"/erp/agriculture/v1/batches/{batch['ref']}.xlsx", headers=H)
    if r.status_code == 501:
        pytest.skip("openpyxl 未安装")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    r = client.get(f"/erp/agriculture/v1/batches/{batch['ref']}/qr.svg", headers=H)
    if r.status_code == 501:
        pytest.skip("segno 未安装")
    assert r.status_code == 200 and b"<svg" in r.content
