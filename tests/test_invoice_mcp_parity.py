"""发票专属读面 MCP 工具（change: fix-invoice-read-mcp-parity 1.x / 3.1）。

红→绿对照：这批工具上线前 MCP 面零个发票工具（内核 tool_annotations 无任何
`invoice*`），agent 团队只能经 REST 看见申请队列/回执/抵扣/核对。这里建真模板层
lane（同一 data_dir、同一投影方法），断言每个读工具都能拉到与 REST 同源的投影。

内核替身只提供读投影所需的两个方法（query_events / query_entries），不连库。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("fastmcp")

from fastmcp import FastMCP  # noqa: E402

from fd_erp_vertical_api.config import Settings  # noqa: E402
from fd_erp_vertical_api.drivers import build_drivers  # noqa: E402
from fd_erp_vertical_api.invoice_mcp import register  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PERIOD = "2026-11"


class StubKernel:
    """只答读投影：申请事件 + 空分录。"""

    def __init__(self, events: list[dict]):
        self.events = events

    def query_events(self, *, event_type=None, limit=200, after_event_id=0,
                     lane=None, **_kw):
        page = [e for e in self.events if int(e["id"]) > int(after_event_id or 0)]
        return {"items": page[:limit], "completeness": {"complete": True}}

    def query_entries(self, *, offset=0, limit=200, **_kw):
        return {"data": [], "rows_returned": 0, "total": 0}


def _confirm_customer(drivers, code: str) -> str:
    created = drivers.master.create_entity("customer", {"code": code, "name": code})
    drivers.master.confirm_request(created["request_id"])
    return created["entity_id"]


@pytest.fixture()
def drivers(tmp_path):
    settings = Settings(tenant_id="t_mcp", data_dir=str(tmp_path / "data"))
    stub = StubKernel([])
    d = build_drivers(settings, stub)
    cust_id = _confirm_customer(d, "C-001")
    # 申请事件要等客户 id 建好才造；stub 是同一个对象，已装配的车道都读它。
    stub.events.append({
        "id": 1, "stable_id": "IR-C-001-000001", "event_type": "invoice_requested",
        "lane": "draft", "status": "accepted",
        "occurred_at": "2026-11-10T09:00:00",
        "payload": {"customer_id": cust_id, "title": "示范客户一号",
                    "tax_id": "91310000XXXX", "order_id": "SO-1"},
    })
    return d


def _call(mcp: FastMCP, name: str, args: dict | None = None):
    from fastmcp.client import Client

    async def run():
        async with Client(mcp) as client:
            return await client.call_tool(name, args or {})

    return asyncio.run(run())


def _mcp(drivers) -> FastMCP:
    mcp: FastMCP = FastMCP("test-invoice-read")
    register(mcp, drivers)
    return mcp


def test_tool_surface_manifest_matches_registered_tools(drivers):
    """声明面（tool-surface.json）与真注册的工具必须一一对应。"""
    manifest = json.loads((ROOT / "tool-surface.json").read_text(encoding="utf-8"))
    from fastmcp.client import Client

    async def names():
        async with Client(_mcp(drivers)) as client:
            return {t.name for t in await client.list_tools()}

    assert asyncio.run(names()) == set(manifest["tool_annotations"])


def test_read_tools_return_same_projections_as_rest(drivers):
    mcp = _mcp(drivers)

    queue = _call(mcp, "list_invoice_requests", {"status": "all"})
    assert queue.data["rows_returned"] == 1
    assert queue.data["data"][0]["requestId"] == "IR-C-001-000001"
    # 单客户视图（对应 REST ue/invoice-requests）：只回该客户。
    cust = queue.data["data"][0]["customerId"]
    assert _call(mcp, "list_invoice_requests",
                 {"status": "all", "customer_id": cust}).data["rows_returned"] == 1
    assert _call(mcp, "list_invoice_requests",
                 {"status": "all", "customer_id": "nobody"}).data["rows_returned"] == 0

    # 已通过、尚无回执 → 未开票清单看得见；开票后消失。
    gap = _call(mcp, "unissued_invoices")
    assert gap.data["rows_returned"] == 1
    drivers.invoice_receipts.record("IR-C-001-000001", "NO-20261110",
                                    "2026-11-10", "1000", expected_amount="1000")
    assert _call(mcp, "unissued_invoices").data["rows_returned"] == 0
    rec = _call(mcp, "invoice_receipt_reconciliation")
    assert rec.data["counts"]["issued"] == 1
    assert _call(mcp, "receipts_for", {"request_ref": "IR-C-001-000001"}).data["rows_returned"] == 1

    # 台账/抵扣/核对/汇总与 REST 同源方法。
    drivers.cn_invoices.register("purchase", "vat-special", "NO-P-1", "1130",
                                 rate="13", issued_on="2026-11-12")
    ded = _call(mcp, "invoice_deduction", {"period": PERIOD})
    assert ded.data["data"]["tiers"]["pendingCertification"]["count"] == 1
    assert _call(mcp, "invoice_reconciliation", {"period": PERIOD}).data["data"]["period"] == PERIOD
    assert _call(mcp, "invoice_summary", {"period": PERIOD}).data is not None
    assert _call(mcp, "list_invoices", {"direction": "purchase"}).data["rows_returned"] == 1
    one = _call(mcp, "get_invoice", {"key_or_number": "NO-P-1"})
    assert one.data["found"] is True and one.data["data"]["number"] == "NO-P-1"
