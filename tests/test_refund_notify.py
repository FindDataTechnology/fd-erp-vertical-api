"""退款通知（change fix-storefront-transaction-consistency §5，第四事件）。

判据：`shop_merchant_refund` 成功后给买家发退款邮件（与受理/到账/发货同构）；
SMTP 未配或无邮箱时退款照常成功、不发信、不报错。

本地 DB-free 断言：退款路由源码里确实调了 notify.send_async（旧实现没有调用，
此断言在旧码上红）。真正的端到端（SMTP 配/不配两态）在 CI 的
`test_storefront_public.py::test_refund_sends_notification` 里跑。
"""
from __future__ import annotations

import inspect

import fd_erp_vertical_api.storefront as sf


def test_refund_route_calls_notify_send_async():
    src = inspect.getsource(sf)
    # 定位退款路由函数体
    marker = "async def shop_merchant_refund"
    assert marker in src, "退款路由不见了"
    body = src[src.index(marker):]
    body = body[:body.index("@app.")] if "@app." in body[20:] else body
    assert "notify.send_async" in body, "退款成功路径没有发通知（第四事件缺失）"
