"""农业溯源 REST 面（change: add-agriculture-traceability-vertical P0）。

- 业务面走内部页集 `agriculture.admin`（grant `agri.read` / `agri.write`），
  不进客户端页集载荷；经办人用 `X-ERP-Staff` 留痕。
- 匿名溯源页挂在店面公开路由 `/shop/{tenant}/trace/{token}`（与匿名商品同一
  身份模型：路径里的 tenant 必须等于本进程租户，否则 404）。
- 公开面只输出白名单字段；令牌不可枚举，作废即失效。
"""
from __future__ import annotations

import html
import io
from typing import Any

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from fd_erp_vertical_templates.agriculture import AgricultureBook
from fd_erp_vertical_templates.errors import TemplateError

from .drivers import Drivers
from .envelope import list_shell, ok_shell
from .errors import ApiError, adapt_exception
from .pagesets import PagesetAuth, require_grant

PAGESET_AGRI = "agriculture.admin"
TENANT_HEADER = "X-ERP-Tenant"
STAFF_HEADER = "X-ERP-Staff"


def _xlsx_bytes(rows: list[dict[str, Any]]) -> bytes:
    try:
        from openpyxl import Workbook
    except ImportError as exc:  # pragma: no cover - 镜像应装
        raise ApiError("NOT_WIRED", "Excel 导出依赖 openpyxl 未安装") from exc
    wb = Workbook()
    ws = wb.active
    ws.title = "作业记录"
    ws.append(["日期", "类型", "记录号", "地块", "作物", "数量", "单位", "操作人", "作废"])
    for r in rows:
        ws.append([r["date"], r["type"], r["ref"], r["plot"], r["crop"],
                   r["qty"], r["unit"], r["person"], r["voided"]])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def register_agriculture_face(app, settings, d: Drivers, auth: PagesetAuth) -> None:
    def agri_route(grant: str):
        def _dep(request: Request) -> dict[str, Any]:
            request.state.erp_grant = grant
            require_grant(auth, PAGESET_AGRI, grant)
            staff = request.headers.get(STAFF_HEADER, "").strip()
            if not staff:
                raise ApiError("AUTH_REQUIRED",
                               f"缺少经办人身份头 {STAFF_HEADER}")
            return {"staff": staff}
        return _dep

    def _book() -> AgricultureBook:
        return d.agriculture

    def _run(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except TemplateError as exc:
            raise adapt_exception(exc) from exc

    # ---- 主数据 ----

    @app.post("/erp/agriculture/v1/master/{kind}")
    async def agri_create_master(kind: str, body: dict[str, Any],
                                 ctx: dict = Depends(agri_route("agri.write"))):
        return ok_shell(_run(_book().create_master, kind, body, by=ctx["staff"]))

    @app.get("/erp/agriculture/v1/master/{kind}")
    async def agri_list_master(kind: str, request: Request,
                               ctx: dict = Depends(agri_route("agri.read"))):
        include = (request.query_params.get("include_voided") or "").lower() in ("1", "true")
        rows = _run(_book().masters, kind, include_voided=include)
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    @app.patch("/erp/agriculture/v1/master/{ref}")
    async def agri_revise_master(ref: str, body: dict[str, Any],
                                 ctx: dict = Depends(agri_route("agri.write"))):
        return ok_shell(_run(_book().revise_master, ref, body, by=ctx["staff"]))

    @app.post("/erp/agriculture/v1/master/{ref}/void")
    async def agri_void_master(ref: str, body: dict[str, Any],
                               ctx: dict = Depends(agri_route("agri.write"))):
        return ok_shell(_run(_book().void_master, ref,
                             str(body.get("reason") or ""), by=ctx["staff"]))

    # ---- 作业记录 ----

    @app.post("/erp/agriculture/v1/operations")
    async def agri_create_operation(body: dict[str, Any],
                                    ctx: dict = Depends(agri_route("agri.write"))):
        kind = str(body.get("kind") or "").strip()
        payload = {k: v for k, v in body.items()
                   if k not in ("kind", "client_ref")}
        return ok_shell(_run(_book().record_operation, kind, payload,
                             by=ctx["staff"],
                             client_ref=body.get("client_ref")))

    @app.get("/erp/agriculture/v1/operations")
    async def agri_list_operations(request: Request,
                                   ctx: dict = Depends(agri_route("agri.read"))):
        q = request.query_params
        rows = _run(_book().operations,
                    kind=(q.get("kind") or "").strip() or None,
                    plot=(q.get("plot") or "").strip() or None,
                    batch=(q.get("batch") or "").strip() or None,
                    date_from=(q.get("from") or "").strip() or None,
                    date_to=(q.get("to") or "").strip() or None,
                    include_voided=(q.get("include_voided") or "").lower() in ("1", "true"))
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    @app.get("/erp/agriculture/v1/operations.xlsx")
    async def agri_export_operations(request: Request,
                                     ctx: dict = Depends(agri_route("agri.read"))):
        q = request.query_params
        rows = _run(_book().export_rows,
                    plot=(q.get("plot") or "").strip() or None,
                    batch=(q.get("batch") or "").strip() or None,
                    date_from=(q.get("from") or "").strip() or None,
                    date_to=(q.get("to") or "").strip() or None)
        return Response(_xlsx_bytes(rows),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition":
                                 'attachment; filename="agriculture.xlsx"'})

    @app.get("/erp/agriculture/v1/operations/{ref}/history")
    async def agri_operation_history(ref: str,
                                     ctx: dict = Depends(agri_route("agri.read"))):
        return ok_shell({"ref": ref, "history": _run(
            _book().history, "operation", ref)})

    @app.get("/erp/agriculture/v1/master/{ref}/history")
    async def agri_master_history(ref: str,
                                  ctx: dict = Depends(agri_route("agri.read"))):
        return ok_shell({"ref": ref, "history": _run(
            _book().history, "master", ref)})

    @app.patch("/erp/agriculture/v1/operations/{ref}")
    async def agri_revise_operation(ref: str, body: dict[str, Any],
                                    ctx: dict = Depends(agri_route("agri.write"))):
        return ok_shell(_run(_book().revise_operation, ref, body, by=ctx["staff"]))

    @app.post("/erp/agriculture/v1/operations/{ref}/void")
    async def agri_void_operation(ref: str, body: dict[str, Any],
                                  ctx: dict = Depends(agri_route("agri.write"))):
        return ok_shell(_run(_book().void_operation, ref,
                             str(body.get("reason") or ""), by=ctx["staff"]))

    # ---- 安全间隔期提醒 ----

    @app.get("/erp/agriculture/v1/reminders")
    async def agri_reminders(request: Request,
                             ctx: dict = Depends(agri_route("agri.read"))):
        try:
            days = int(request.query_params.get("days") or 3)
        except ValueError as exc:
            raise ApiError("INVALID_ARGUMENT", "days 须为整数") from exc
        rows = _run(_book().reminders, days_ahead=days)
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    # ---- 批次 ----

    @app.post("/erp/agriculture/v1/batches")
    async def agri_create_batch(body: dict[str, Any],
                                ctx: dict = Depends(agri_route("agri.write"))):
        return ok_shell(_run(
            _book().create_batch,
            str(body.get("plot") or ""), str(body.get("crop") or ""),
            str(body.get("start") or ""), str(body.get("end") or ""),
            code=(str(body.get("code")).strip() if body.get("code") else None),
            by=ctx["staff"]))

    @app.get("/erp/agriculture/v1/batches")
    async def agri_list_batches(ctx: dict = Depends(agri_route("agri.read"))):
        rows = _run(_book().batches)
        return list_shell(rows, offset=0, limit=len(rows) or 1,
                          extra={"total": len(rows)})

    @app.get("/erp/agriculture/v1/batches/{ref}.xlsx")
    async def agri_export_batch(ref: str,
                                ctx: dict = Depends(agri_route("agri.read"))):
        rows = _run(_book().export_rows, batch=ref)
        return Response(_xlsx_bytes(rows),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{ref}.xlsx"'})

    @app.get("/erp/agriculture/v1/batches/{ref}/qr.svg")
    async def agri_qr(ref: str, request: Request,
                      ctx: dict = Depends(agri_route("agri.read"))):
        token = _run(_book().token_of, ref)
        try:
            import segno
        except ImportError as exc:  # pragma: no cover
            raise ApiError("NOT_WIRED", "二维码依赖 segno 未安装") from exc
        url = (str(request.base_url).rstrip("/")
               + f"/shop/{settings.tenant_id}/trace/{token}")
        buf = io.BytesIO()
        segno.make(url, error="m").save(buf, kind="svg", scale=4, border=2)
        return Response(buf.getvalue(), media_type="image/svg+xml")

    # 放在 `.xlsx` 之后：`/batches/{ref}` 会吃掉带后缀的段，FastAPI 按注册顺序匹配。
    @app.get("/erp/agriculture/v1/batches/{ref}")
    async def agri_get_batch(ref: str,
                             ctx: dict = Depends(agri_route("agri.read"))):
        return ok_shell(_run(_book().batch, ref))

    @app.post("/erp/agriculture/v1/batches/{ref}/void")
    async def agri_void_batch(ref: str, body: dict[str, Any],
                              ctx: dict = Depends(agri_route("agri.write"))):
        return ok_shell(_run(_book().void_batch, ref,
                             str(body.get("reason") or ""), by=ctx["staff"]))

    # ---- 匿名溯源 ----

    def _trace(tenant: str, token: str) -> dict[str, Any]:
        if tenant != settings.tenant_id:
            raise ApiError("NOT_FOUND", "追溯页不存在")
        out = _run(_book().trace_by_token, token)
        if out is None:
            raise ApiError("NOT_FOUND", "追溯页不存在")
        return out

    @app.get("/shop/{tenant}/trace/{token}.json")
    async def agri_trace_json(tenant: str, token: str):
        return JSONResponse(_trace(tenant, token))

    @app.get("/shop/{tenant}/trace/{token}")
    async def agri_trace_page(tenant: str, token: str):
        data = _trace(tenant, token)
        timeline = "".join(
            f"<li><b>{html.escape(str(x.get('date') or ''))}</b>"
            f"<span>{html.escape(str(x.get('type') or ''))}</span>"
            f"<em>{html.escape(str(x.get('note') or ''))}</em></li>"
            for x in data.get("timeline") or [])
        compliance = data.get("compliance") or {}
        body = f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>溯源 · {html.escape(str(data.get('batch') or ''))}</title>
<style>body{{font:16px/1.7 system-ui,-apple-system,sans-serif;margin:0;background:#f7f5ef;color:#15211c}}
main{{max-width:680px;margin:0 auto;padding:24px}}h1{{font-size:22px;margin:0 0 4px}}
.meta{{color:#52605a;margin-bottom:18px}}ul{{list-style:none;padding:0}}
li{{background:#fff;border:1px solid #dfe5df;border-radius:10px;padding:12px 14px;margin:8px 0}}
li span{{margin-left:10px;color:#2f6b4f}}li em{{display:block;color:#52605a;font-style:normal;font-size:14px}}
.ok{{color:#1f7a4d;font-weight:600}}.bad{{color:#b23b2e;font-weight:600}}</style>
</head><body><main>
<h1>{html.escape(str(data.get('product') or '产品'))}</h1>
<div class="meta">批次 {html.escape(str(data.get('batch') or ''))} ·
产地 {html.escape(str(data.get('origin') or ''))} ·
种植单位 {html.escape(str(data.get('grower') or ''))}</div>
<ul>{timeline}</ul>
<p>安全间隔期：<span class="{'ok' if compliance.get('safe_interval_met') else 'bad'}">
{'已满足' if compliance.get('safe_interval_met') else '未满足'}</span></p>
<p class="meta">本页由寻数溯源台账生成，数据来自生产记录；不含内部成本与客户信息。</p>
</main></body></html>"""
        return HTMLResponse(body)
