"""storefront-infra-wiring 单元自检（DB-free，任何机器可跑）。

1.1 notify：未配置 SMTP 静默跳过；配置后经 SMTP_SSL 登录并发送。
1.2 stock：未配 REDIS_HOST 回落 flock；配了则走 SET NX PX 锁。
1.3 media：图片写入 settings.rustfs_bucket（部署为 shop-media），键按租户隔离。
1.4 tracking：未配置 provider 返回 None；http + URL 启用 HttpTrackingProvider。
"""
from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest


# ---- 1.1 买家邮件 ----

def test_notify_skips_without_smtp(monkeypatch):
    import fd_erp_vertical_api.notify as notify
    before = notify.stats()["skipped"]
    assert notify.send(SimpleNamespace(), "buyer@example.com", "s", "b") is False
    assert notify.stats()["skipped"] == before + 1


def test_notify_sends_when_configured(monkeypatch):
    import fd_erp_vertical_api.notify as notify
    seen: dict = {}

    class FakeSMTP:
        def __init__(self, host, port, **kw):
            seen["addr"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def login(self, user, pwd):
            seen["login"] = (user, pwd)

        def send_message(self, msg):
            seen["to"] = msg["To"]

    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)
    settings = SimpleNamespace(smtp_host="smtp.example.com", smtp_user="u@example.com",
                               smtp_password="pwd", notify_from=None, smtp_port=465)
    assert notify.send(settings, "buyer@example.com", "订单已受理", "body") is True
    assert seen["addr"] == ("smtp.example.com", 465)
    assert seen["login"] == ("u@example.com", "pwd")
    assert seen["to"] == "buyer@example.com"


# ---- 1.2 库存锁 ----

def test_stock_flock_fallback_without_redis(tmp_path, monkeypatch):
    monkeypatch.delenv("REDIS_HOST", raising=False)
    from fd_erp_vertical_templates.stock import StockStore
    st = StockStore("t", tmp_path)
    st.set([{"code": "A", "qty": 2}])
    assert st.reserve([{"code": "A", "qty": 1}])["reserved"] == {"A": 1}
    assert st.get("A") == 1


def test_stock_redis_lock_uses_set_nx_px(tmp_path, monkeypatch):
    sent: list[bytes] = []

    class FakeSock:
        def sendall(self, data):
            sent.append(data)

        def recv(self, n):
            return b"+OK\r\n"

        def close(self):
            pass

    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: FakeSock())
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    from fd_erp_vertical_templates.stock import StockStore
    st = StockStore("t", tmp_path)
    st.set([{"code": "A", "qty": 1}])
    cmds = b"".join(sent)
    assert b"SET" in cmds and b"NX" in cmds and b"PX" in cmds
    assert b"DEL" in cmds


# ---- 1.3 图片专用桶 ----

def test_media_writes_to_configured_bucket():
    from fd_erp_vertical_api.media import MediaStore
    calls: dict = {}

    class FakeClient:
        def put_object(self, **kw):
            calls.update(kw)

    settings = SimpleNamespace(rustfs_endpoint="http://rustfs", rustfs_bucket="shop-media",
                               rustfs_region="us-east-1", rustfs_ak="ak", rustfs_sk="sk")
    store = MediaStore(settings)
    store._client = lambda: FakeClient()  # type: ignore[method-assign]
    name = store.put("acme", b"\x89PNG\r\n\x1a\nx", "png")
    assert calls["Bucket"] == "shop-media"
    assert calls["Key"] == f"shop/acme/{name}"


# ---- 1.4 物流轨迹 ----

def test_tracking_provider_config():
    import fd_erp_vertical_api.tracking as tr
    assert tr.provider(SimpleNamespace(track_provider=None, track_api_url=None)) is None
    p = tr.provider(SimpleNamespace(track_provider="http", track_api_url="http://track"))
    assert isinstance(p, tr.HttpTrackingProvider)
