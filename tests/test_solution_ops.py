"""FACET erp / ecommerce solution-ops 匿名上游读面。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from fd_erp_vertical_api.app import create_app
from fd_erp_vertical_api.cart import CartStore
from fd_erp_vertical_api.config import Settings
from fd_erp_vertical_api.pagesets import load_pageset_auth

TENANT = "probe-tenant"
GRANTS = '{"supply-chain.ue": ["catalog.read"]}'


class _NullKernel:
    def __getattr__(self, name):  # pragma: no cover
        raise AssertionError(f"ops read face must not call kernel: {name}")


def _write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _seed(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(data_dir / f"masterdata-{TENANT}.jsonl", [
        {"entity_id": "p1", "kind": "product", "event": "create", "status": "confirmed"},
        {"entity_id": "p2", "kind": "product", "event": "update", "status": "confirmed"},
        {"entity_id": "c1", "kind": "customer", "event": "create", "status": "confirmed"},
    ])
    _write_jsonl(data_dir / f"orchestration-{TENANT}.jsonl", [
        {"record": "order", "ref": "SO-1", "event": "proposed", "status": "pending"},
        {"record": "order", "ref": "SO-1", "event": "cancelled", "status": "cancelled"},
        {"record": "order", "ref": "SO-2", "event": "confirmed", "status": "confirmed"},
        {"record": "fulfillment_handoff", "ref": "FH-1", "event": "created", "status": "open"},
    ])
    _write_jsonl(data_dir / f"inventory-{TENANT}.jsonl", [
        {"kind": "receipt", "event": "submitted"},
    ])
    _write_jsonl(data_dir / f"fulfillment-{TENANT}.jsonl", [
        {"event": "created"},
    ])
    _write_jsonl(data_dir / f"shop-events-{TENANT}.jsonl", [
        {"type": "page_view"},
    ])
    (data_dir / f"stock-{TENANT}.json").write_text("{}", encoding="utf-8")


def _client(tmp_path):
    data_dir = tmp_path / "data"
    _seed(data_dir)
    settings = Settings(
        tenant_id=TENANT,
        data_directory=None  # placeholder never used; dataclass has no such field
    ) if False else Settings(
        tenant_id=TENANT,
        database_url="postgresql://unused/unused",
        base_currency="CNY",
        data_dir=str(data_dir),
        pageset_auth_json=GRANTS,
        retail_channel="retail-online",
        storefront_settlement="offline_transfer",
        storefront_payee="merchant account",
    )
    app = create_app(settings, _NullKernel(),
                     pageset_auth=load_pageset_auth(inline_json=GRANTS),
                     cart_store=CartStore())
    return TestClient(app), data_dir


def test_erp_ops_anonymous_and_projects_real_ledger(tmp_path):
    client, _ = _client(tmp_path)
    res = client.get("/api/solution/erp/ops")
    assert res.status_code == 200
    ops = res.json()
    assert ops["schema"] == "solution-ops/v1"
    assert ops["domain"] == "erp"
    by_id = {c["id"]: c for c in ops["evaluation"]["checks"]}
    assert by_id["master_data"]["detail"].startswith("3 个实体")
    assert by_id["order_pipeline"]["detail"] == "2 笔订单（confirmed 1 / cancelled 1）"
    metrics = {m["id"]: m["value"] for m in ops["metrics"]}
    assert metrics["erp_orders_total"] == 2
    assert metrics["erp_orders_cancelled"] == 1
    # 匿名读面不得泄露租户标识或内核 DSN。
    text = res.text.lower()
    for forbidden in (TENANT.lower(), "postgres", "unused", "svc.cluster.local"):
        assert forbidden not in text


def test_ecommerce_ops_reports_real_storefront_state_and_stock_warning(tmp_path):
    client, _ = _client(tmp_path)
    res = client.get("/api/solution/ecommerce/ops")
    assert res.status_code == 200
    ops = res.json()
    assert ops["domain"] == "ecommerce"
    assert ops["evaluation"]["status"] == "pass"
    by_id = {c["id"]: c for c in ops["evaluation"]["checks"]}
    assert by_id["catalog_visible"]["detail"].startswith("2 个")
    signals = {s["id"]: s for s in ops["monitoring"]["signals"]}
    assert signals["stock_levels"]["ok"] is False
    assert ops["monitoring"]["status"] == "fail"
    metrics = {m["id"]: m["value"] for m in ops["metrics"]}
    assert metrics["storefront_products"] == 2
    assert metrics["storefront_stock_items"] == 0


def test_ops_route_reports_honest_failure_when_no_ledger(tmp_path):
    # create_app 的驱动装配会创建空 data_dir；此时读面必须如实报 0 项通过，
    # 而不是回落到派生检查造绿。
    settings = Settings(
        tenant_id=TENANT,
        base_currency="CNY",
        data_dir=str(tmp_path / "empty-data"),
        pageset_auth_json=GRANTS,
    )
    app = create_app(settings, _NullKernel(),
                     pageset_auth=load_pageset_auth(inline_json=GRANTS),
                     cart_store=CartStore())
    res = TestClient(app).get("/api/solution/erp/ops")
    assert res.status_code == 200
    ops = res.json()
    assert ops["evaluation"]["status"] == "fail"
    assert ops["evaluation"]["counts"]["pass"] == 0
    assert ops["monitoring"]["status"] == "fail"

