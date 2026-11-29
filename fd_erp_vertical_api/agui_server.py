"""ASGI 入口：把 AG-UI 试点作为独立进程起在现有 ERP 镜像里（换 command 即可）。

部署形态：用 **同一 fd-erp-vertical-api 镜像**，command 覆盖为
  uvicorn fd_erp_vertical_api.agui_server:app --host 0.0.0.0 --port 8080
环境变量：
  ERP_BASE_URL   现有 ERP 服务地址，如 http://fd-erp:8080
  ERP_TENANT     本试点服务的租户
  ERP_AGUI_GRANT_JTI / ERP_AGUI_GRANT_BUDGET  可选，代 agent 携带的 Grant 头
不碰线上 ERP 的 create_app，故零业务改动、可整体下线。
"""
from __future__ import annotations

import os

from .agui import backend_from_env, build_agui_app

app = build_agui_app(backend_from_env(), token=os.environ.get("ERP_AGUI_TOKEN"))
