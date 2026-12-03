"""ASGI 入口：把发票专属读面的 MCP 工具作为独立进程起在现有 ERP 镜像里。

部署形态与 `agui_server.py` 同构——**同一 fd-erp-vertical-api 镜像**，command 覆盖为
  uvicorn fd_erp_vertical_api.mcp_server:app --host 0.0.0.0 --port 8080
MCP 端点：`/mcp`（streamable HTTP）。读的是本进程 `ERP_API_DATA_DIR` 下的同一份
模板层事件档；不碰 REST 的 create_app，故零业务改动、可整体下线。

change: fix-invoice-read-mcp-parity 1.x。为什么独立入口而不挂进 create_app：
fastmcp 只是本包的 `mcp` extra，REST 基础安装不需要它；独立入口让「要 MCP 的部署
才装 fastmcp」，与 agui 试点同一取舍。
"""
from __future__ import annotations

from .invoice_mcp import build_mcp

app = build_mcp().http_app(path="/mcp")
