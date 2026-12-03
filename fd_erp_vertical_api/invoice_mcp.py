"""发票专属读面的 MCP 工具（change: fix-invoice-read-mcp-parity 1.x）。

**为什么落在这里而不是内核**：内核（fd-erp-ledger-mcp）定位「行业无关账本」，数据在
Postgres；发票台账（`CnInvoiceBook`）与回执车道（`InvoiceReceiptLane`）的状态是
`ERP_API_DATA_DIR` 下的 JSONL 事件档，只有本进程的 `drivers.build_drivers` 构造得出。
把工具放内核要么复制一份 JSONL 解析（第二实现、两处漂移），要么让内核去读本服务的
data_dir（层次倒置、且它没有那个路径）。所以读面的宿主是模板层运行时——数据在哪，
工具在哪。内核 INSTRUCTIONS 也明写「开票/税务不在本内核能力范围」。

**与 REST 同源**：每个工具都委托 `Drivers.cn_invoices` / `drivers.invoices` /
`drivers.invoice_receipts` 的同一个投影方法，不另写取数、不改账。写面（审核/登记/红冲）
不在这里——审核已由内核 `decide_event` 覆盖，本模块只读。
"""
from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from .drivers import build_drivers
from .kernel_client import build_kernel_client

#: 读工具的行为属性（mcp-surface-contract）。全部只读、幂等。
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False,
              "idempotentHint": True, "openWorldHint": False}


def _customer_ids(drivers: Any) -> set[str]:
    """本租户全部客户。agent 团队是租户级调用者，不按某个员工的归属过滤。"""
    return {str(s["entity_id"]) for s in drivers.master.list_entities(kind="customer")}


def register(mcp: FastMCP, drivers: Any) -> None:
    """把这批读工具挂到 mcp 上。drivers 由调用方按 Settings 装配（与 REST 同一份）。"""

    @mcp.tool(annotations=_READ_ONLY)
    def list_invoice_requests(status: str = "pending",
                              date_from: str | None = None,
                              date_to: str | None = None,
                              customer_id: str | None = None) -> dict[str, Any]:
        """开票申请队列：默认只看待审（`status=all` 看全部）。

        对应 REST `GET se/invoice-requests`（租户视图）与 `GET ue/invoice-requests`
        （给 `customer_id` 收窄到单个客户）。巡检岗靠它报积压、拍板岗靠它持门——
        没有它，团队能审一条申请却看不见队列里还有多少在等。
        """
        want = (status or "").strip().lower()
        state = None if want == "all" else (want or "pending")
        ids = ({str(customer_id)} if str(customer_id or "").strip()
               else _customer_ids(drivers))
        out = drivers.invoices.requests_for_customers(
            ids, status=state, date_from=date_from, date_to=date_to)
        rows = out["rows"]
        extra = {k: v for k, v in out.items() if k != "rows"}
        return {"data": rows, "rows_returned": len(rows), "ok": True, **extra}

    @mcp.tool(annotations=_READ_ONLY)
    def receipts_for(request_ref: str) -> dict[str, Any]:
        """某条开票申请的回执：开了几张、金额、开具日、核对结论。"""
        rows = drivers.invoice_receipts.receipts_for(request_ref)
        return {"data": rows, "rows_returned": len(rows), "ok": True}

    @mcp.tool(annotations=_READ_ONLY)
    def unissued_invoices() -> dict[str, Any]:
        """未开票清单：已通过审核、尚无有效回执的申请。

        巡检岗靠它报「答应开票却还没开」的积压。`unverified` 与「没开票」是两件事，
        由 `invoice_receipt_reconciliation` 分开看。
        """
        out = drivers.invoice_receipts.unissued(_customer_ids(drivers))
        rows = out["rows"]
        return {"data": rows, "rows_returned": len(rows),
                "caliber_note": out.get("caliber_note"), "ok": True}

    @mcp.tool(annotations=_READ_ONLY)
    def invoice_receipt_reconciliation() -> dict[str, Any]:
        """回执核对视图：每张已通过申请的状态、有效回执、核对结论与差额。"""
        out = drivers.invoice_receipts.reconciliation(_customer_ids(drivers))
        rows = out["rows"]
        return {"data": rows, "rows_returned": len(rows),
                "counts": out.get("counts"), "ok": True}

    @mcp.tool(annotations=_READ_ONLY)
    def invoice_deduction(period: str) -> dict[str, Any]:
        """本期进项三档（可抵/待认证/不可抵，税额合计 + 逐票）。

        对应 REST `GET fi/invoices/deduction`。复盘岗算「本期能抵多少」的直接读数。
        """
        return {"data": drivers.cn_invoices.deduction(period), "rows_returned": 0, "ok": True}

    @mcp.tool(annotations=_READ_ONLY)
    def invoice_reconciliation(period: str) -> dict[str, Any]:
        """账上进项税 vs 台账可抵税额（对应 REST `fi/invoices/reconciliation`）。

        差额通常是手工直接记进项科目的金额——不在台账里、无法证明可抵；这正是
        复核岗最该看见的那条缝。
        """
        return {"data": drivers.cn_invoices.reconcile(period), "rows_returned": 0, "ok": True}

    @mcp.tool(annotations=_READ_ONLY)
    def invoice_summary(period: str) -> dict[str, Any]:
        """期间发票汇总（对应 REST `GET fi/reports/invoice-summary`）。"""
        return {"data": drivers.cn_invoices.filing_summary(period), "rows_returned": 0, "ok": True}

    @mcp.tool(annotations=_READ_ONLY)
    def list_invoices(direction: str | None = None) -> dict[str, Any]:
        """发票台账（对应 REST `GET fi/invoices`）：`direction` 可筛 sale/purchase。"""
        rows = drivers.cn_invoices.invoices(direction=direction)
        return {"data": rows, "rows_returned": len(rows), "ok": True}

    @mcp.tool(annotations=_READ_ONLY)
    def get_invoice(key_or_number: str) -> dict[str, Any]:
        """单票（对应 REST `GET fi/invoices/{number}`）：按 key 或票号查一张。"""
        row = drivers.cn_invoices.invoice(key_or_number)
        return {"data": row, "found": row is not None, "rows_returned": 0, "ok": True}


def build_mcp(settings: Any = None) -> FastMCP:
    """按 Settings 装配并返回一个可 `run()` / `http_app()` 的 MCP。"""
    if settings is None:
        from .config import Settings
        settings = Settings.from_env()
    drivers = build_drivers(settings, build_kernel_client(settings))
    mcp: FastMCP = FastMCP("fd-erp-invoice-read",
                           instructions="ERP 发票专属读面：申请队列、回执、未开票清单、"
                                        "抵扣资格、金额核对、台账与单票。只读。")
    register(mcp, drivers)
    return mcp
