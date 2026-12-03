"""店面公开读面测试（change establish-ai-native-ecommerce-stack 0.3）。

判据（对应 spec `ecommerce-storefront` 的三条 requirement）：
1. 匿名可读：不带任何身份头时 200；
2. 只出零售渠道商品：下架 / 无零售价 / 非该渠道可见的商品一律不出现；
3. 不泄露内部口径：响应不含 entity_id / supplier_id / 成本价 / B2B 客户专属价。

**本测试不连数据库**：店面的两个读面只走主数据（JSONL 事件档）与取价规则簿，
不碰内核表。因此它能在任何机器上跑（含 CI），与 API 套件里那批需要
`erp_test_b` 的用例不同——那些在本机没有隧道时是 skip/error，会掩盖回归。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from fd_erp_vertical_api.app import create_app
from fd_erp_vertical_api.cart import CartStore
from fd_erp_vertical_api.config import Settings

TENANT = "api_e2e"
CHANNEL = "retail-online"
MERCHANT_TOKEN = "test-merchant-token"
MERCHANT_H = {"X-ERP-Merchant-Token": MERCHANT_TOKEN,
              "X-ERP-Tenant": "api_e2e"}
RETAIL_DAY = {"valid_from": "2026-01-01", "valid_to": "2099-12-31"}


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    """每个用例重置公开面限流桶（所有 TestClient 共用同一来源，跨用例累计会误触 429）。"""
    from fd_erp_vertical_api import storefront as _sf
    _sf._RATE_BUCKETS.clear()
    yield
    _sf._RATE_BUCKETS.clear()


def _retail_rule(*, product="*", channel="*", price="99.00"):
    return {"layer": "retail",
            "scope": {"product_code": product, "channel_id": channel},
            "price": price, **RETAIL_DAY,
            "rate_source": "retail/price-list/v1"}


@pytest.fixture()
def shop(tmp_path):
    """店面客户端 + 主数据种子。返回 (client, master, pricing)。"""
    settings = Settings(tenant_id=TENANT, data_dir=str(tmp_path / "data"),
                        retail_channel=CHANNEL,
                        merchant_token=MERCHANT_TOKEN,
                        storefront_settlement="offline_transfer",
                        storefront_payee="示例银行 6222-0000-1111")
    client = TestClient(create_app(settings, cart_store=CartStore()))
    master = client.app.state.drivers.master
    pricing = client.app.state.drivers.pricing

    def product(code, name):
        req = master.create_entity("product", {
            "code": code, "name": name, "category": "饮料", "base_price": "10",
            "units": [{"unit": "件", "kind": "base", "rate": "1"},
                      {"unit": "箱", "kind": "sales", "rate": "12"}]})
        master.confirm_request(req["request_id"])

    product("SKU-001", "零售可售商品")
    product("SKU-002", "无零售价商品")
    product("SKU-003", "已下架商品")
    product("SKU-004", "非零售渠道商品")
    pool = master.create_entity("product_pool", {
        "name": "零售渠道池", "visibility": "authorized", "org_path": "/零售",
        "product_codes": ["SKU-001", "SKU-002", "SKU-003"]})
    master.confirm_request(pool["request_id"])
    master.confirm_request(
        master.authorize_pool(pool["entity_id"], channels=[CHANNEL])["request_id"])
    snap = master.find_by_code("product", "SKU-003")
    master.confirm_request(
        master.set_lifecycle(snap["entity_id"], "stop_selling")["request_id"])
    for code in ("SKU-001", "SKU-003", "SKU-004"):   # SKU-002 故意无零售价
        pricing.confirm_rule(pricing.add_rule(_retail_rule(product=code))["request_id"])
    return client, master, pricing, settings


def _get(client, path):
    return client.get(path, headers={})   # 显式空头：证明匿名可读


def test_anonymous_read_without_any_identity(shop):
    client, *_ = shop
    r = _get(client, f"/shop/{TENANT}/products")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert [c["productId"] for c in body["data"]] == ["SKU-001"]


def test_no_retail_price_is_not_sellable_and_not_backfilled(shop):
    """SKU-002 在渠道池内、有 base_price，但没有零售价 → 必须不出现。"""
    client, *_ = shop
    body = _get(client, f"/shop/{TENANT}/products").json()
    assert "SKU-002" not in [c["productId"] for c in body["data"]]


def test_delisted_and_out_of_channel_excluded(shop):
    client, *_ = shop
    ids = [c["productId"] for c in _get(client, f"/shop/{TENANT}/products").json()["data"]]
    assert "SKU-003" not in ids   # 下架
    assert "SKU-004" not in ids   # 不在零售渠道池


def test_detail_404_for_non_sellable(shop):
    client, *_ = shop
    for code in ("SKU-002", "SKU-003", "SKU-004"):
        assert _get(client, f"/shop/{TENANT}/products/{code}").status_code == 404, code


def test_detail_ok_and_no_internal_caliber(shop):
    client, *_ = shop
    r = _get(client, f"/shop/{TENANT}/products/SKU-001")
    assert r.status_code == 200, r.text
    card = r.json()["data"]
    assert float(card["unit_price"]) == 99.0
    assert card["price_source"] == "retail/price-list/v1"
    blob = json.dumps(card, ensure_ascii=False)
    for forbidden in ("entity_id", "supplier_id", "base_price", "cost",
                      "list_price", "customer_price"):
        assert forbidden not in blob, forbidden


def test_cross_tenant_is_404(shop):
    client, *_ = shop
    assert _get(client, "/shop/intruder_tenant/products").status_code == 404
    assert _get(client, "/shop/intruder_tenant/products/SKU-001").status_code == 404


def test_store_closed_when_retail_channel_unset(shop):
    """零售渠道未配置 = 店面关闭：空集合，**不回落成全量商品可见**。"""
    client, _master, _pricing, settings = shop
    client.app.state.drivers  # 闭包读 settings 同一对象
    object.__setattr__(settings, "retail_channel", None)  # frozen dataclass
    body = _get(client, f"/shop/{TENANT}/products").json()
    assert body["data"] == [] and body["channel"] is None
    assert _get(client, f"/shop/{TENANT}/products/SKU-001").status_code == 404


def test_shop_paths_are_an_explicit_list_not_a_prefix(shop):
    """身份闸只对登记过的店面路径让行；`/shop/` 下的其他路径仍要租户头。"""
    from fd_erp_vertical_api.app import SHOP_RE
    assert SHOP_RE.match("/shop/api_e2e/products")
    assert SHOP_RE.match("/shop/api_e2e/products/SKU-001")
    assert SHOP_RE.match("/shop/api_e2e/orders")
    assert SHOP_RE.match("/shop/api_e2e/orders/SO-1")
    assert not SHOP_RE.match("/shop/api_e2e/anything-else")   # 未登记 → 仍过租户闸
    assert not SHOP_RE.match("/shop/api_e2e/orders/SO-1/refund")  # 未登记的子路径同理


# ---- 0.5 缓存与枚举面 ----

def test_cache_headers_on_public_reads(shop):
    client, *_ = shop
    r = _get(client, f"/shop/{TENANT}/products")
    assert "public" in r.headers["cache-control"]
    assert r.headers["etag"].startswith('W/"shop-')
    d = _get(client, f"/shop/{TENANT}/products/SKU-001")
    assert "public" in d.headers["cache-control"]
    assert "etag" in d.headers


def test_conditional_get_returns_304(shop):
    client, *_ = shop
    first = _get(client, f"/shop/{TENANT}/products")
    etag = first.headers["etag"]
    second = client.get(f"/shop/{TENANT}/products",
                        headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""


def test_etag_changes_with_filter(shop):
    """不同过滤参数必须拿不同 ETag——否则客户端会拿 A 的 304 当 B 的结果。"""
    client, *_ = shop
    base = _get(client, f"/shop/{TENANT}/products").headers["etag"]
    filtered = _get(client, f"/shop/{TENANT}/products?keyword=可售").headers["etag"]
    assert base != filtered


def test_no_id_enumeration_beyond_public_catalog(shop):
    """不提供「按 id 探测他人商品」的接口：任何不可售/不存在/越域的 id 都是同一个
    404 且响应体不含该 id 之外的任何信息（不泄露存在性）。"""
    client, *_ = shop
    codes = ["SKU-002", "SKU-003", "SKU-004", "DOES-NOT-EXIST", "SKU-001-typo"]
    bodies = []
    for code in codes:
        r = _get(client, f"/shop/{TENANT}/products/{code}")
        assert r.status_code == 404, code
        bodies.append(json.dumps(r.json()["error"]["code"]))
    # 全部同一个错误码，无法从错误形态区分「不存在」与「存在但不可售」
    assert set(bodies) == {'"NOT_FOUND"'}


def test_cross_tenant_body_does_not_echo_tenant(shop):
    client, *_ = shop
    r = _get(client, "/shop/intruder_tenant/products/SKU-001")
    assert r.status_code == 404
    # 不回显请求里的租户标识——越域探测拿不到「这个租户存在/不存在」的区分
    assert "intruder_tenant" not in json.dumps(r.json(), ensure_ascii=False)


def test_rate_limit_returns_429_with_retryable_code(shop, monkeypatch):
    """匿名面按来源地址限流：超窗返回 429 + 可退避的错误码。"""
    from fd_erp_vertical_api import storefront
    client, *_ = shop
    monkeypatch.setattr(storefront, "_RATE_MAX_PER_WINDOW", 3)
    storefront._RATE_BUCKETS.clear()
    codes = []
    for _ in range(5):
        r = _get(client, f"/shop/{TENANT}/products")
        codes.append(r.status_code)
    assert codes[:3] == [200, 200, 200]
    assert codes[3:] == [429, 429]
    err = _get(client, f"/shop/{TENANT}/products").json()["error"]
    assert err["code"] == "RATE_LIMITED_PUBLIC"
    assert "退避" in err["hint"]


def test_rate_limit_is_per_source_not_global(shop, monkeypatch):
    """甲地址打满不该连累乙地址——否则一个爬虫就能把整站锁死。"""
    from fd_erp_vertical_api import storefront
    client, *_ = shop
    monkeypatch.setattr(storefront, "_RATE_MAX_PER_WINDOW", 2)
    storefront._RATE_BUCKETS.clear()
    for _ in range(3):
        _get(client, f"/shop/{TENANT}/products")   # 第 3 次被限流（来源=testclient）
    assert "testclient" in storefront._RATE_BUCKETS
    storefront._rate_check("other-host")           # 另一来源不受影响
    assert len(storefront._RATE_BUCKETS["other-host"]) == 1


# ---- 零售下单 / 到账（change establish-ai-native-ecommerce-stack 0.7/0.9/0.11/0.12）----

SHIP = {"name": "李四", "phone": "13900000000", "address": "示例省示例市"}


def test_anonymous_order_roundtrip(shop):
    """0.7：匿名下单 → 凭单号查回，且状态为待付款。"""
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/orders",
                    json={"lines": [{"productId": "SKU-001", "qty": 2}],
                          "shipTo": SHIP}, headers={})
    assert r.status_code == 200, r.text
    body = r.json()["data"]
    assert body["settlement_mode"] == "prepaid"
    assert body["payment_state"] == "awaiting_payment"
    assert float(body["amount_total"]) == 198.0     # 99 × 2

    got = client.get(f"/shop/{TENANT}/orders/{body['order_ref']}", headers={})
    assert got.status_code == 200
    assert got.json()["data"]["status"] == "pending"
    # storefront-privacy：自查读面脱敏电话，不返回完整号码
    assert SHIP["phone"] not in json.dumps(got.json())
    masked = got.json()["data"]["shipped_to"]["phone"]
    assert masked.startswith("139") and "*" in masked and masked.endswith("0000")


def test_order_missing_shipping_is_rejected_with_field(shop):
    """0.9：缺收货信息被拒并指名缺项。"""
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/orders",
                    json={"lines": [{"productId": "SKU-001", "qty": 1}]}, headers={})
    assert r.status_code == 400
    assert r.json()["error"]["detail"]["missing"] == "shipTo"

    bad = client.post(f"/shop/{TENANT}/orders",
                      json={"lines": [{"productId": "SKU-001", "qty": 1}],
                            "shipTo": {"name": "李四"}}, headers={})
    assert bad.status_code == 400
    assert "phone" in json.dumps(bad.json()["error"])


def test_order_unbuyable_product_rejected(shop):
    """无零售价 / 下架商品不能下单（与读面同一判据）。"""
    client, *_ = shop
    for code in ("SKU-002", "SKU-003"):
        r = client.post(f"/shop/{TENANT}/orders",
                        json={"lines": [{"productId": code, "qty": 1}],
                              "shipTo": SHIP}, headers={})
        assert r.status_code >= 400, (code, r.status_code)


def test_order_idempotency_key_replays_first_result(shop):
    client, *_ = shop
    h = {"Idempotency-Key": "k-1"}
    first = client.post(f"/shop/{TENANT}/orders",
                        json={"lines": [{"productId": "SKU-001", "qty": 1}],
                              "shipTo": SHIP}, headers=h)
    second = client.post(f"/shop/{TENANT}/orders",
                         json={"lines": [{"productId": "SKU-001", "qty": 1}],
                               "shipTo": SHIP}, headers=h)
    assert first.json()["data"]["order_ref"] == second.json()["data"]["order_ref"]
    assert second.json()["data"]["duplicate"] is True


def test_b2b_order_not_visible_via_storefront(shop):
    """B2B 订单号经店面查询一律 404（不泄露存在性）。"""
    client, *_ = shop
    r = client.get(f"/shop/{TENANT}/orders/SO-DOESNOTEXIST", headers={})
    assert r.status_code == 404


def test_payment_requires_merchant_identity(shop):
    """到账登记要商家身份：匿名请求与「只带租户头」都不可达（D1 被堵的洞）。"""
    client, *_ = shop
    r = client.post("/shop/api_e2e/orders/SO-1/payment",
                    json={"amount": "99", "proofRef": "x"}, headers={})
    assert r.status_code == 401
    # 租户名就在公开路径里：把它复制进请求头不构成授权
    r2 = client.post(f"/shop/{TENANT}/orders/SO-1/payment",
                     json={"amount": "99", "proofRef": "x"},
                     headers={"X-ERP-Tenant": TENANT})
    assert r2.status_code == 401
    # 格式正确但错误的令牌同样拒绝
    r3 = client.post(f"/shop/{TENANT}/orders/SO-1/payment",
                     json={"amount": "99", "proofRef": "x"},
                     headers={"X-ERP-Merchant-Token": "wrong"})
    assert r3.status_code == 401


def test_payment_then_confirm_gate(shop):
    """0.11/0.12：登记到账后可确认；重复登记幂等。"""
    client, *_ = shop
    created = client.post(f"/shop/{TENANT}/orders",
                          json={"lines": [{"productId": "SKU-001", "qty": 1}],
                                "shipTo": SHIP}, headers={}).json()["data"]
    ref = created["order_ref"]
    orders = client.app.state.drivers.orders
    # 未到账确认被拦
    from fd_erp_vertical_templates.errors import TemplateError
    import pytest as _pytest
    req_id = orders._latest(ref)["request_id"]
    with _pytest.raises(TemplateError) as ei:
        orders.confirm_order(req_id)
    assert "尚未到账" in ei.value.message

    h = MERCHANT_H
    ok = client.post(f"/shop/{TENANT}/orders/{ref}/payment",
                     json={"amount": "99", "proofRef": "bank-1"}, headers=h)
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["requires_posting"] is False
    dup = client.post(f"/shop/{TENANT}/orders/{ref}/payment",
                      json={"amount": "99", "proofRef": "bank-1"}, headers=h)
    assert dup.json()["data"]["duplicate"] is True

    assert orders.confirm_order(req_id)["status"] == "confirmed"
    got = client.get(f"/shop/{TENANT}/orders/{ref}", headers={}).json()["data"]
    assert got["payment_state"] == "received"
    assert got["status"] == "confirmed"


def test_budget_exhausted_maps_to_422_not_500(shop):
    """预算不足必须是可解释的 422，不能是 500 INTERNAL。

    2026-11-25 线上实撞：模板层抛 BUDGET_EXHAUSTED，但 API 的 adapt_exception
    不认识这个码，兜成 500「服务内部错误」——调用方看不出是「额度不够」。
    """
    client, *_ = shop
    body = {"lines": [{"productId": "SKU-001", "qty": 10}], "shipTo": SHIP}
    r = client.post(f"/shop/{TENANT}/orders", json=body,
                    headers={"Idempotency-Key": "budget-1",
                             "X-ERP-Grant-Jti": "jti-budget",
                             "X-ERP-Grant-Budget": "1"})
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "BUDGET_EXHAUSTED"
    assert err["detail"]["order_total"]
    assert err["detail"]["remaining"]


def test_merchant_orders_list_and_confirm_route(shop):
    """商家面：列表能看到新单；未到账确认 409；到账后确认成功且重复确认幂等。"""
    client, *_ = shop
    created = client.post(f"/shop/{TENANT}/orders",
                          json={"lines": [{"productId": "SKU-001", "qty": 1}],
                                "shipTo": SHIP}, headers={}).json()["data"]
    ref = created["order_ref"]

    listed = client.get(f"/shop/{TENANT}/merchant/orders", headers=MERCHANT_H)
    assert listed.status_code == 200, listed.text
    row = next(r for r in listed.json()["data"] if r["order_ref"] == ref)
    assert row["payment_state"] == "awaiting_payment"
    assert row["fulfillment_state"] == "unfulfilled"
    # 字段裁剪：不含买家电话与地址全文
    assert "13800000001" not in listed.text and SHIP["address"] not in listed.text

    # 未到账确认：409 WORKFLOW_STATE（确认即放货）
    blocked = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm",
                          headers=MERCHANT_H)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "WORKFLOW_STATE"

    paid = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment",
                       json={"amount": created["amount_total"],
                             "proofRef": "bank-m1"}, headers=MERCHANT_H)
    assert paid.status_code == 200, paid.text

    ok = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm",
                     headers=MERCHANT_H)
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["status"] == "confirmed"
    assert ok.json()["data"]["handoff_ref"].startswith("FH-")

    again = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm",
                        headers=MERCHANT_H)
    assert again.status_code == 200
    assert again.json()["data"]["duplicate"] is True
    assert again.json()["data"]["handoff_ref"] == ok.json()["data"]["handoff_ref"]

    after = client.get(f"/shop/{TENANT}/merchant/orders", headers=MERCHANT_H)
    row2 = next(r for r in after.json()["data"] if r["order_ref"] == ref)
    assert row2["payment_state"] == "received"
    assert row2["fulfillment_state"] == "handed_off"


def test_merchant_routes_require_token_and_tenant_header(shop):
    """商家路由两道闸：无令牌 401；不带租户头也过不了全局租户闸。"""
    client, *_ = shop
    assert client.get(f"/shop/{TENANT}/merchant/orders").status_code == 401
    r = client.get(f"/shop/{TENANT}/merchant/orders",
                   headers={"X-ERP-Merchant-Token": MERCHANT_TOKEN})  # 无租户头
    assert r.status_code == 401


def test_payment_instructions_anonymous(shop):
    """付款指引匿名可读，来自租户声明；不含内部字段。"""
    client, *_ = shop
    got = client.get(f"/shop/{TENANT}/payment-instructions", headers={})
    assert got.status_code == 200, got.text
    data = got.json()["data"]
    assert data["settlement"] == "offline_transfer"
    assert data["payee"]
    assert "转账备注" in data["instructions"]
    assert "data_dir" not in got.text


def test_payment_instructions_not_declared_is_not_wired(tmp_path):
    """未声明收款方式 ⇒ 如实 NOT_WIRED，不造默认收款账户。"""
    settings = Settings(tenant_id=TENANT, data_dir=str(tmp_path / "data"),
                        retail_channel=CHANNEL)
    client = TestClient(create_app(settings, cart_store=CartStore()))
    r = client.get(f"/shop/{TENANT}/payment-instructions", headers={})
    assert r.status_code == 501
    assert r.json()["error"]["code"] == "NOT_WIRED"


def test_merchant_routes_fail_closed_without_token_config(tmp_path):
    """进程未配商家令牌 ⇒ 503 MERCHANT_NOT_CONFIGURED（不回落到租户头）。"""
    settings = Settings(tenant_id=TENANT, data_dir=str(tmp_path / "data"),
                        retail_channel=CHANNEL)
    client = TestClient(create_app(settings, cart_store=CartStore()))
    r = client.post(f"/shop/{TENANT}/orders/SO-1/payment",
                    json={"amount": "1", "proofRef": "x"},
                    headers={"X-ERP-Tenant": TENANT,
                             "X-ERP-Merchant-Token": "anything"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "MERCHANT_NOT_CONFIGURED"


def test_storefront_profile_default_theme(shop):
    """未声明装修 ⇒ 系统默认预设，并如实标 declared=false。"""
    client, *_ = shop
    got = client.get(f"/shop/{TENANT}/storefront-profile", headers={})
    assert got.status_code == 200, got.text
    data = got.json()["data"]
    assert data["theme"]["preset"] == "wholesale"
    assert data["theme"]["declared"] is False
    assert data["theme"]["tokens"]["paper"].startswith("#")
    assert data["payment"]["settlement"] == "offline_transfer"
    for internal in ("data_dir", "ERP_STOREFRONT", "storefront_theme"):
        assert internal not in got.text


def _theme_client(tmp_path, raw):
    settings = Settings(tenant_id=TENANT, data_dir=str(tmp_path / "data"),
                        retail_channel=CHANNEL,
                        storefront_theme=raw,
                        storefront_title="装修示例店")
    return TestClient(create_app(settings, cart_store=CartStore()))


def test_storefront_profile_theme_override_applied(tmp_path):
    client = _theme_client(
        tmp_path, '{"preset":"market","tokens":{"accent":"#2f4a36","density":"compact"}}')
    data = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]
    assert data["shop_title"] == "装修示例店"
    assert data["theme"]["preset"] == "market"
    assert data["theme"]["tokens"]["accent"] == "#2f4a36"
    assert data["theme"]["tokens"]["density"] == "compact"
    assert data["theme"]["rejected"] == []


def test_storefront_profile_bad_token_rejected_not_fatal(tmp_path):
    """坏令牌只丢弃并记原因；未知预设记 errors 且回落默认——店面不整页失败。"""
    client = _theme_client(
        tmp_path, '{"preset":"corner-shop","tokens":{"paper":"url(x)","ink":"#eeeeee","bogus":1}}')
    data = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]
    theme = data["theme"]
    assert theme["preset"] == "corner-shop"
    assert theme["tokens"]["paper"]  # 回落预设默认
    assert {r["key"] for r in theme["rejected"]} == {"paper", "ink", "bogus"}
    # 生效令牌里绝不出现商家原始串（rejected 只作诊断回显，不进样式表）
    assert "url(" not in json.dumps(theme["tokens"])

    bad_preset = _theme_client(tmp_path, '{"preset":"nope"}')
    theme2 = bad_preset.get(f"/shop/{TENANT}/storefront-profile").json()["data"]["theme"]
    assert theme2["preset"] == "wholesale"
    assert theme2["errors"]


def _theme_file_client(tmp_path, raw_env=None):
    settings = Settings(tenant_id=TENANT, data_dir=str(tmp_path / "data"),
                        retail_channel=CHANNEL,
                        merchant_token=MERCHANT_TOKEN,
                        storefront_theme=raw_env)
    return TestClient(create_app(settings, cart_store=CartStore())), tmp_path / "data"


def test_theme_file_wins_over_env(tmp_path):
    from fd_erp_vertical_templates.storefront_theme import write_theme_file

    client, data_dir = _theme_file_client(tmp_path, '{"preset":"corner-shop"}')
    theme = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]["theme"]
    assert theme["source"] == "env" and theme["preset"] == "corner-shop"

    write_theme_file(str(data_dir), {"preset": "market"})
    theme2 = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]["theme"]
    assert theme2["source"] == "file" and theme2["preset"] == "market"


def test_bad_theme_file_falls_back_with_reason(tmp_path):
    client, data_dir = _theme_file_client(tmp_path, '{"preset":"corner-shop"}')
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "storefront-theme.json").write_text("{broken", encoding="utf-8")
    theme = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]["theme"]
    assert theme["source"] == "env" and theme["preset"] == "corner-shop"
    assert theme.get("file_error")


def test_merchant_theme_read_and_write(tmp_path):
    from fd_erp_vertical_templates.storefront_theme import read_theme_file

    client, _ = _theme_file_client(tmp_path)
    assert client.get(f"/shop/{TENANT}/merchant/theme").status_code == 401
    got = client.get(f"/shop/{TENANT}/merchant/theme", headers=MERCHANT_H)
    assert got.status_code == 200
    assert got.json()["data"]["theme"]["source"] == "default"

    bad = client.put(f"/shop/{TENANT}/merchant/theme", headers=MERCHANT_H,
                     json={"preset": "nope"})
    assert bad.status_code == 400
    assert bad.json()["error"]["detail"]["problems"]

    ok = client.put(f"/shop/{TENANT}/merchant/theme", headers=MERCHANT_H,
                    json={"preset": "market", "tokens": {"density": "compact"}})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["theme"]["source"] == "file"
    declared, err = read_theme_file(str(tmp_path / "data"))
    assert err is None and declared["preset"] == "market"

    profile = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]["theme"]
    assert profile["source"] == "file" and profile["tokens"]["density"] == "compact"


def test_acp_discovery_declares_only_implemented(tmp_path):
    settings = Settings(tenant_id=TENANT, data_dir=str(tmp_path / "data"))
    client = TestClient(create_app(settings, cart_store=CartStore()))
    got = client.get("/.well-known/acp.json", headers={})
    assert got.status_code == 200
    data = got.json()
    assert data["protocol"]["name"] == "acp"
    assert set(data["transports"]) == {"rest", "mcp"}
    assert set(data["capabilities"]["services"]) == {"checkout", "carts"}
    assert data["api_base_url"].endswith(f"/shop/{TENANT}/acp")


def test_acp_checkout_session_lifecycle(shop):
    client, *_ = shop
    buyer = {"name": "ACP 买家", "phone": "13800000033"}
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 2}],
                             "buyer": buyer},
                       headers={"Idempotency-Key": "acp-1"})
    assert made.status_code == 201, made.text
    view = made.json()["data"]
    assert view["id"].startswith("SO-") and view["status"] == "ready_for_payment"
    assert view["totals"][-1]["amount"] > 0
    ref = view["id"]

    got = client.get(f"/shop/{TENANT}/acp/checkout_sessions/{ref}").json()["data"]
    assert got["status"] == "ready_for_payment" and got["line_items"][0]["quantity"] == 2

    done = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{ref}/complete")
    assert done.status_code == 200
    assert done.json()["data"]["status"] == "ready_for_payment"   # 不到账，只给指引
    orders = client.app.state.drivers.orders
    assert not any(e.get("record") == "payment_received"
                   for e in orders._events() if e.get("order_ref") == ref)

    paid = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment",
                       json={"amount": view["totals"][-1]["amount"] / 100,
                             "proofRef": "acp-bank-1"}, headers=MERCHANT_H)
    assert paid.status_code == 200
    after = client.get(f"/shop/{TENANT}/acp/checkout_sessions/{ref}").json()["data"]
    assert after["status"] == "completed"


def test_acp_requires_buyer_contact(shop):
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                    json={"line_items": [{"item_id": "SKU-001", "quantity": 1}],
                          "buyer": {"name": "只留名"}})
    assert r.status_code == 400
    assert "buyer.phone" in r.json()["error"]["detail"]["missing"]


# ---- storefront-stock-integrity ----

def _stock_of(client, code):
    return client.get(f"/shop/{TENANT}/merchant/stock", headers=MERCHANT_H).json()["data"]["stock"].get(code)


def test_acp_amend_rereverses_stock_and_refuses_shortage(shop):
    """ACP 改行必须动库存（change fix-storefront-transaction-consistency §1）。

    旧实现只 amend 不预占：改大→超卖（库存不动却多了货）；这里证新实现：
    - 买 3（库存 5→2），改买 5 → 报缺货，库存仍 2，订单仍 3 件；
    - 改买 1 → 释放原 3、按 1 重预占，库存 = 初始 − 1 = 4。
    """
    client, *_ = shop
    client.put(f"/shop/{TENANT}/merchant/stock",
               json={"items": [{"code": "SKU-001", "qty": 5}]}, headers=MERCHANT_H)
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 3}],
                             "buyer": {"name": "甲", "phone": "13800000001"}})
    assert made.status_code == 201, made.text
    ref = made.json()["data"]["id"]
    assert _stock_of(client, "SKU-001") == 2

    # 改买 5：库存只剩 2（+本次已占 3），新预占要 5 → 缺货，原单原状
    over = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{ref}",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 5}]})
    assert over.status_code >= 400, over.text
    assert _stock_of(client, "SKU-001") == 2, "缺货时库存不得被改行吃掉"
    still = client.get(f"/shop/{TENANT}/acp/checkout_sessions/{ref}").json()["data"]
    assert still["line_items"][0]["quantity"] == 3, still

    # 改买 1：释放原 3、按 1 重占 → 库存 = 5 − 1 = 4
    ok = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{ref}",
                     json={"line_items": [{"item_id": "SKU-001", "quantity": 1}]})
    assert ok.status_code == 200, ok.text
    assert _stock_of(client, "SKU-001") == 4, "改小应按新量重预占"


def test_acp_reserves_and_releases_stock(shop):
    client, *_ = shop
    client.put(f"/shop/{TENANT}/merchant/stock",
               json={"items": [{"code": "SKU-001", "qty": 5}]}, headers=MERCHANT_H)
    assert _stock_of(client, "SKU-001") == 5
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 2}],
                             "buyer": {"name": "甲", "phone": "13800000001"}})
    assert made.status_code == 201, made.text
    ref = made.json()["data"]["id"]
    assert _stock_of(client, "SKU-001") == 3            # ACP 也预占
    can = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{ref}/cancel")
    assert can.status_code == 200, can.text
    assert _stock_of(client, "SKU-001") == 5            # ACP 取消回补


def test_fractional_qty_rejected(shop):
    client, *_ = shop
    for q in ("1.5", 2.9):
        r = client.post(f"/shop/{TENANT}/orders",
                        json={"lines": [{"productId": "SKU-001", "qty": q}],
                              "shipTo": SHIP}, headers={})
        assert r.status_code == 400, (q, r.status_code, r.text)


def test_cancel_does_not_inflate_untracked_stock(shop):
    client, *_ = shop
    # 下单时 SKU-001 未跟踪 → 无预占
    ref = _new_order(client)["order_ref"]
    # 之后商家才设库存
    client.put(f"/shop/{TENANT}/merchant/stock",
               json={"items": [{"code": "SKU-001", "qty": 5}]}, headers=MERCHANT_H)
    client.post(f"/shop/{TENANT}/orders/{ref}/cancel", headers={})
    assert _stock_of(client, "SKU-001") == 5            # 不凭空加回


def test_reports_count_order_once_after_confirm(shop):
    client, *_ = shop
    ref = _new_order(client)["order_ref"]
    client.post(f"/shop/{TENANT}/orders/{ref}/payment",
                json={"amount": "99", "proofRef": "r-1"}, headers=MERCHANT_H)
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm", headers=MERCHANT_H)
    rep = client.get(f"/shop/{TENANT}/merchant/reports", headers=MERCHANT_H).json()["data"]
    row = next((p for p in rep["top_products"] if p["product"] == "SKU-001"), None)
    assert row is not None and row["qty"] == 1          # 确认不翻倍


def test_acp_mcp_subset(shop):
    client, *_ = shop
    init = client.post(f"/shop/{TENANT}/acp/mcp",
                       json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {}}).json()
    assert init["result"]["protocolVersion"] in ("2025-11-25", "2025-06-18", "2025-03-26")
    tools = client.post(f"/shop/{TENANT}/acp/mcp",
                        json={"jsonrpc": "2.0", "id": 2,
                              "method": "tools/list"}).json()["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "search_products", "get_product", "get_payment_instructions",
        "create_checkout_session", "get_checkout_session",
        "complete_checkout_session", "cancel_checkout_session",
        "update_checkout_session"}
    made = client.post(f"/shop/{TENANT}/acp/mcp",
                       json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "create_checkout_session",
                                        "arguments": {
                                            "line_items": [{"item_id": "SKU-001",
                                                            "quantity": 1}],
                                            "buyer": {"name": "MCP 买家",
                                                      "phone": "13800000044"}}}}).json()
    assert made["result"]["structuredContent"]["id"].startswith("SO-")
    unknown = client.post(f"/shop/{TENANT}/acp/mcp",
                          json={"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                "params": {"name": "delete_checkout_session"}}).json()
    assert unknown["error"]["code"] == -32602
    bad_method = client.post(f"/shop/{TENANT}/acp/mcp",
                             json={"jsonrpc": "2.0", "id": 5, "method": "nope"}).json()
    assert bad_method["error"]["code"] == -32601


def test_acp_store_discovery(shop):
    client, *_ = shop
    got = client.get(f"/shop/{TENANT}/acp").json()["data"]
    assert got["seller"]["id"] == TENANT
    assert got["api_base_url"].endswith(f"/shop-api/shop/{TENANT}/acp")
    assert set(got["capabilities"]["services"]) == {"checkout", "carts"}


def test_merchant_theme_delete_restores_env(tmp_path):
    from fd_erp_vertical_templates.storefront_theme import write_theme_file

    client, data_dir = _theme_file_client(tmp_path, '{"preset":"corner-shop"}')
    write_theme_file(str(data_dir), {"preset": "market"})
    assert client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]["theme"]["source"] == "file"
    assert client.delete(f"/shop/{TENANT}/merchant/theme").status_code == 401
    gone = client.delete(f"/shop/{TENANT}/merchant/theme", headers=MERCHANT_H)
    assert gone.status_code == 200 and gone.json()["data"]["deleted"] is True
    theme = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]["theme"]
    assert theme["source"] == "env" and theme["preset"] == "corner-shop"
    again = client.delete(f"/shop/{TENANT}/merchant/theme", headers=MERCHANT_H)
    assert again.json()["data"]["deleted"] is False


def test_acp_carts_lifecycle(shop):
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/carts",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 2}]})
    assert made.status_code == 201, made.text
    cart = made.json()["data"]
    cid = cart["id"]
    assert cart["line_items"][0]["unit_amount"] == 9900
    assert cart["totals"][-1]["amount"] == 19800

    got = client.get(f"/shop/{TENANT}/acp/carts/{cid}").json()["data"]
    assert got["line_items"][0]["quantity"] == 2

    upd = client.put(f"/shop/{TENANT}/acp/carts/{cid}",
                     json={"line_items": [{"item_id": "SKU-001", "quantity": 1}]})
    assert upd.json()["data"]["totals"][-1]["amount"] == 9900

    bad = client.post(f"/shop/{TENANT}/acp/carts",
                      json={"line_items": [{"item_id": "SKU-NOPE", "quantity": 1}]})
    assert bad.status_code == 400

    cancel = client.post(f"/shop/{TENANT}/acp/carts/{cid}/cancel")
    assert cancel.status_code == 200 and cancel.json()["data"]["canceled"] is True
    assert client.get(f"/shop/{TENANT}/acp/carts/{cid}").status_code == 404


def test_acp_checkout_from_cart(shop):
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/carts",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 2}]})
    cid = made.json()["data"]["id"]
    order = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                        json={"cart_id": cid,
                              "buyer": {"name": "篮转单", "phone": "13800000077"}})
    assert order.status_code == 201, order.text
    view = order.json()["data"]
    assert view["totals"][-1]["amount"] == 19800
    assert client.get(f"/shop/{TENANT}/acp/carts/{cid}").status_code == 404

    missing = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                          json={"buyer": {"name": "x", "phone": "1"}})
    assert missing.status_code == 400
    assert "line_items/cart_id" in missing.json()["error"]["detail"]["missing"]


def test_acp_cancel_unpaid_session(shop):
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 1}],
                             "buyer": {"name": "取消", "phone": "13800000011"}})
    sid = made.json()["data"]["id"]
    res = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{sid}/cancel",
                      json={"reason": "买错了"})
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "canceled"
    again = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{sid}/cancel")
    assert again.status_code == 200 and again.json()["data"]["status"] == "canceled"


def test_cancel_paid_session_is_conflict(shop):
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 1}],
                             "buyer": {"name": "已付", "phone": "13800000012"}})
    view = made.json()["data"]
    sid = view["id"]
    client.post(f"/shop/{TENANT}/merchant/orders/{sid}/payment",
                json={"amount": view["totals"][-1]["amount"] / 100,
                      "proofRef": "bank-cancel"}, headers=MERCHANT_H)
    res = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{sid}/cancel")
    assert res.status_code == 409


def test_merchant_cancel_route(shop):
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 1}],
                             "buyer": {"name": "商家取消", "phone": "13800000013"}})
    sid = made.json()["data"]["id"]
    assert client.post(f"/shop/{TENANT}/merchant/orders/{sid}/cancel").status_code == 401
    ok = client.post(f"/shop/{TENANT}/merchant/orders/{sid}/cancel",
                     json={"reason": "缺货"}, headers=MERCHANT_H)
    assert ok.status_code == 200 and ok.json()["data"]["status"] == "cancelled"


def test_canceled_order_keeps_amount_and_lines(shop):
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 2}],
                             "buyer": {"name": "取消保留", "phone": "13800000021"}})
    view = made.json()["data"]
    sid = view["id"]
    client.post(f"/shop/{TENANT}/acp/checkout_sessions/{sid}/cancel")
    got = client.get(f"/shop/{TENANT}/orders/{sid}").json()["data"]
    assert got["status"] == "cancelled"
    assert got["amount_total"] == "198"
    assert got["lines"] and got["lines"][0]["product"] == "SKU-001"


def test_acp_update_session_reprices(shop):
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 1}],
                             "buyer": {"name": "改单", "phone": "13800000031"}})
    sid = made.json()["data"]["id"]
    upd = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{sid}",
                      json={"line_items": [{"item_id": "SKU-001", "quantity": 3}]})
    assert upd.status_code == 200, upd.text
    assert upd.json()["data"]["totals"][-1]["amount"] == 29700
    # 改单后仍可取消（新提案 pending）
    assert client.post(f"/shop/{TENANT}/acp/checkout_sessions/{sid}/cancel").status_code == 200
    # 已取消不可再改
    again = client.post(f"/shop/{TENANT}/acp/checkout_sessions/{sid}",
                        json={"line_items": [{"item_id": "SKU-001", "quantity": 1}]})
    assert again.status_code == 409


def test_refund_sends_notification(shop, monkeypatch):
    """§5 退款是第四件通知：record_refund 成功后给买家发信；缺 SMTP/邮箱则静默。"""
    import fd_erp_vertical_api.notify as notify
    sent: list[tuple] = []
    monkeypatch.setattr(notify, "send_async",
                        lambda st, to, subj, body: sent.append((to, subj, body)))
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 1}],
                             "buyer": {"name": "退款", "phone": "13800000042"}})
    sid = made.json()["data"]["id"]
    amount = made.json()["data"]["totals"][-1]["amount"] / 100
    client.post(f"/shop/{TENANT}/merchant/orders/{sid}/payment",
                json={"amount": str(amount), "proofRef": "b-1"}, headers=MERCHANT_H)
    ok = client.post(f"/shop/{TENANT}/merchant/orders/{sid}/refund",
                     json={"amount": "5", "proofRef": "rf-2",
                           "idempotencyKey": "rf-2"}, headers=MERCHANT_H)
    assert ok.status_code == 200, ok.text
    assert any("退款" in c[1] for c in sent), f"退款未发通知：{sent}"


def test_idempotency_survives_app_rebuild(shop, tmp_path, dsn):
    """§2 重启不丢幂等键：同一 api_base 重建 app 后同键仍回放首单。"""
    import dataclasses
    from fastapi.testclient import TestClient
    from fd_erp_vertical_api.app import create_app
    from fd_erp_vertical_api.cart import CartStore
    from fd_erp_vertical_api.kernel_client import InProcessKernelClient
    from tests.conftest import _make_settings

    client, *_ = shop
    h = {"Idempotency-Key": "restart-key"}
    body = {"lines": [{"productId": "SKU-B", "qty": 1}], "shipTo": SHIP}
    first = client.post(f"/shop/{TENANT}/orders", json=body, headers=h).json()["data"]

    base = dataclasses.replace(
        _make_settings(tmp_path, dsn), retail_channel="retail-online",
        merchant_token="e2e-merchant-token",
        storefront_settlement="offline_transfer",
        storefront_payee="示例银行 6222-e2e")
    rebuilt = TestClient(create_app(base, InProcessKernelClient(base),
                                    cart_store=CartStore()))
    again = rebuilt.post(f"/shop/{TENANT}/orders", json=body, headers=h).json()["data"]
    assert again["order_ref"] == first["order_ref"], "重建后同键应回放首单，不应新建"
    assert again.get("duplicate") is True


def test_refund_fact_route(shop):
    client, *_ = shop
    made = client.post(f"/shop/{TENANT}/acp/checkout_sessions",
                       json={"line_items": [{"item_id": "SKU-001", "quantity": 1}],
                             "buyer": {"name": "退款", "phone": "13800000041"}})
    view = made.json()["data"]
    sid = view["id"]
    amount = view["totals"][-1]["amount"] / 100
    assert client.post(f"/shop/{TENANT}/merchant/orders/{sid}/refund",
                       json={"amount": "1", "proofRef": "x"}).status_code == 401
    # 未到账不可退
    early = client.post(f"/shop/{TENANT}/merchant/orders/{sid}/refund",
                        json={"amount": "1", "proofRef": "x"}, headers=MERCHANT_H)
    assert early.status_code == 409
    client.post(f"/shop/{TENANT}/merchant/orders/{sid}/payment",
                json={"amount": str(amount), "proofRef": "bank-refund"},
                headers=MERCHANT_H)
    ok = client.post(f"/shop/{TENANT}/merchant/orders/{sid}/refund",
                     json={"amount": "20", "proofRef": "rf-1",
                           "idempotencyKey": "rf-1"}, headers=MERCHANT_H)
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["requires_posting"] is False
    got = client.get(f"/shop/{TENANT}/orders/{sid}").json()["data"]
    assert got["refunded_total"] == "20"


def test_merchant_changes_price_stage_and_apply(shop):
    client, *_ = shop
    assert client.get(f"/shop/{TENANT}/merchant/changes").status_code == 401
    staged = client.post(f"/shop/{TENANT}/merchant/changes",
                         json={"kind": "price",
                               "items": [{"product_code": "SKU-001",
                                          "price": "150", "channel": CHANNEL}]},
                         headers=MERCHANT_H)
    assert staged.status_code == 201, staged.text
    cid = staged.json()["data"]["id"]
    # 未 apply 前价格不变
    products = client.get(f"/shop/{TENANT}/products").json()["data"]
    assert float({p["productId"]: p["unit_price"] for p in products}["SKU-001"]) == 99.0
    applied = client.post(f"/shop/{TENANT}/merchant/changes/{cid}/apply",
                          headers=MERCHANT_H)
    assert applied.status_code == 200, applied.text
    assert applied.json()["data"]["status"] == "applied"
    # 冲突规则：同作用域同价目已有规则 → apply 失败时如实报错（这里验证成功路径的新价）
    listed = client.get(f"/shop/{TENANT}/merchant/changes?status=applied",
                        headers=MERCHANT_H).json()["data"]
    assert listed and listed[0]["id"] == cid


def test_merchant_changes_listing_stage_and_discard(shop):
    client, *_ = shop
    staged = client.post(f"/shop/{TENANT}/merchant/changes",
                         json={"kind": "listing",
                               "items": [{"product_code": "SKU-002",
                                          "state": "stop_selling"}]},
                         headers=MERCHANT_H)
    cid = staged.json()["data"]["id"]
    disc = client.post(f"/shop/{TENANT}/merchant/changes/{cid}/discard",
                       headers=MERCHANT_H)
    assert disc.status_code == 200 and disc.json()["data"]["status"] == "discarded"
    bad = client.post(f"/shop/{TENANT}/merchant/changes",
                      json={"kind": "inventory", "items": []}, headers=MERCHANT_H)
    assert bad.status_code == 400


def test_acp_carts_survive_restart(tmp_path):
    settings = Settings(tenant_id=TENANT, data_dir=str(tmp_path / "data"),
                        retail_channel=CHANNEL)
    c1 = TestClient(create_app(settings, cart_store=CartStore()))
    master = c1.app.state.drivers.master
    pricing = c1.app.state.drivers.pricing
    req = master.create_entity("product", {
        "code": "SKU-R1", "name": "重启品", "category": "饮品",
        "base_price": "10", "units": [{"unit": "件", "kind": "base", "rate": "1"}]})
    master.confirm_request(req["request_id"])
    pool = master.create_entity("product_pool", {
        "name": "重启池", "visibility": "authorized", "org_path": "/零售",
        "product_codes": ["SKU-R1"]})
    master.confirm_request(pool["request_id"])
    master.confirm_request(
        master.authorize_pool(pool["entity_id"], channels=[CHANNEL])["request_id"])
    pricing.confirm_rule(pricing.add_rule({
        "layer": "retail",
        "scope": {"product_code": "SKU-R1", "channel_id": CHANNEL},
        "price": "12", "valid_from": "2026-01-01", "valid_to": "2099-12-31",
        "rate_source": "retail/price-list/restart/v1"})["request_id"])

    made = c1.post(f"/shop/{TENANT}/acp/carts",
                   json={"line_items": [{"item_id": "SKU-R1", "quantity": 1}]})
    cid = made.json()["data"]["id"]

    c2 = TestClient(create_app(settings, cart_store=CartStore()))
    got = c2.get(f"/shop/{TENANT}/acp/carts/{cid}")
    assert got.status_code == 200, got.text
    assert got.json()["data"]["line_items"][0]["item_id"] == "SKU-R1"


# ==== shop-v2：内容 / 转化 / 发货（change shop-v2-content-conversion-fulfillment）====


def test_product_content_fields_surfaced(shop):
    """商品富内容（图/详情/规格/变体）经读面透传；缺失时为空的形状。"""
    client, master, _pricing, _settings = shop
    snap = master.find_by_code("product", "SKU-001")
    req = master.update_entity(snap["entity_id"], {
        "images": ["/shop-api/shop/api_e2e/assets/SKU-001.svg"],
        "description": "深层岩泉",
        "specs": {"净含量": "550ml"},
        "variants": [{"id": "case", "label": "整箱", "price": "56.00"}]})
    master.confirm_request(req["request_id"])
    card = _get(client, f"/shop/{TENANT}/products/SKU-001").json()["data"]
    assert card["images"] == ["/shop-api/shop/api_e2e/assets/SKU-001.svg"]
    assert card["description"] == "深层岩泉"
    assert card["specs"] == {"净含量": "550ml"}
    assert card["variants"][0]["id"] == "case"


def test_event_asset_and_funnel(shop):
    """事件匿名上报 → 漏斗按会话去重；资产可读且挡路径上跳。"""
    client, _m, _p, settings = shop
    sess = "sess-uuid-1"
    for kind in ("page_view", "product_view", "cart_add", "checkout_start"):
        r = client.post(f"/shop/{TENANT}/events",
                        json={"kind": kind, "session": sess, "productId": "SKU-001"})
        assert r.status_code == 202, r.text
    # 资产
    folder = settings.data_path() / "shop-assets" / TENANT
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKU-001.svg").write_bytes(b"<svg/>")
    assert client.get(f"/shop/{TENANT}/assets/SKU-001.svg").status_code == 200
    assert client.get(f"/shop/{TENANT}/assets/..%2f..%2fsecret").status_code in (401, 404)
    # 漏斗（商家令牌）
    r = client.get(f"/shop/{TENANT}/merchant/analytics", headers=MERCHANT_H)
    assert r.status_code == 200, r.text
    f = r.json()["data"]["funnel"]
    assert f["counts"]["page_view"] == 1 and f["counts"]["checkout_start"] == 1
    assert f["has_data"] is True


def test_record_shipment_requires_confirmed(shop):
    """未确认不可发货；到账→确认→发货后买家查单见运单号；同单重复发货幂等。"""
    client, *_ = shop
    order = client.post(f"/shop/{TENANT}/orders", json={
        "lines": [{"productId": "SKU-001", "qty": 1}],
        "shipTo": {"name": "买家", "phone": "13800000000", "address": "某地"}}).json()["data"]
    ref = order["order_ref"]
    # 未确认：发货被拒
    bad = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/shipment",
                      headers=MERCHANT_H, json={"carrier": "顺丰", "trackingNo": "SF1"})
    assert bad.status_code >= 400
    # 到账 + 确认
    amt = order["amount_total"]
    p = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment",
                    headers=MERCHANT_H, json={"amount": amt, "proofRef": "BNK-1"})
    assert p.json()["data"]["received"] is True, p.text
    c = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm", headers=MERCHANT_H)
    assert c.json()["data"]["status"] == "confirmed", c.text
    # 发货
    s = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/shipment",
                    headers=MERCHANT_H, json={"carrier": "顺丰", "trackingNo": "SF1"})
    assert s.json()["data"]["shipped"] is True, s.text
    s2 = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/shipment",
                     headers=MERCHANT_H, json={"carrier": "顺丰", "trackingNo": "SF1"})
    assert s2.json()["data"]["duplicate"] is True
    got = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert got["shipment"]["tracking_no"] == "SF1"
    assert got["fulfillment_state"] == "shipped"


# ==== retail-loop-hardening：变体 / 排序 / 库存信号 ====


def test_variant_priced_order(shop):
    """选变体按其价下单；缺价回落基础价；无此变体被拒。"""
    client, master, _p, _s = shop
    snap = master.find_by_code("product", "SKU-001")
    req = master.update_entity(snap["entity_id"], {"variants": [
        {"id": "case", "label": "整箱", "price": "56.00"},
        {"id": "plain", "label": "基础"}]})
    master.confirm_request(req["request_id"])
    body = {"lines": [{"productId": "SKU-001", "qty": 1, "variantId": "case"}],
            "shipTo": {"name": "买家", "phone": "13800000000", "address": "x"}}
    r = client.post(f"/shop/{TENANT}/orders", json=body)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert float(d["amount_total"]) == 56.0
    assert d["lines"][0]["variant"]["id"] == "case"
    assert d["stock_status"] == "unverified"
    # 缺价变体回落基础价（99）
    body["lines"][0]["variantId"] = "plain"
    r2 = client.post(f"/shop/{TENANT}/orders", json=body).json()["data"]
    assert float(r2["amount_total"]) == 99.0
    # 无此变体
    body["lines"][0]["variantId"] = "nope"
    assert client.post(f"/shop/{TENANT}/orders", json=body).status_code >= 400


def test_product_stock_null_and_sorted(shop):
    """库存无源 → stock=null（不装 0）；排序不改变可售集合。"""
    client, *_ = shop
    base = client.get(f"/shop/{TENANT}/products").json()["data"]
    asc = client.get(f"/shop/{TENANT}/products?sort=price_asc").json()["data"]
    desc = client.get(f"/shop/{TENANT}/products?sort=price_desc").json()["data"]
    assert {p["productId"] for p in base} == {p["productId"] for p in asc} == \
        {p["productId"] for p in desc}
    assert all(p.get("stock") is None for p in base)
    prices = [float(p["unit_price"]) for p in asc]
    assert prices == sorted(prices)


# ==== storefront-coupons ====


def _order(client, coupon=None):
    body = {"lines": [{"productId": "SKU-001", "qty": 1}],
            "shipTo": {"name": "买家", "phone": "13800000000", "address": "x"}}
    if coupon:
        body["couponCode"] = coupon
    return client.post(f"/shop/{TENANT}/orders", json=body)


def test_coupon_percent_discount_and_record(shop):
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/merchant/coupons", headers=MERCHANT_H,
                    json={"code": "P10", "kind": "percent", "value": "10"})
    assert r.status_code == 201, r.text
    d = _order(client, "p10").json()["data"]          # 大小写不敏感
    assert float(d["subtotal"]) == 99.0
    assert float(d["discount"]) == 9.9
    assert float(d["amount_total"]) == 89.1
    assert d["coupon"]["code"] == "P10"
    # 不带券不变
    plain = _order(client).json()["data"]
    assert float(plain["amount_total"]) == 99.0 and plain["discount"] == "0"


def test_coupon_rejections(shop):
    client, *_ = shop
    # 未知码
    assert _order(client, "NOPE").status_code >= 400
    # 未达门槛
    client.post(f"/shop/{TENANT}/merchant/coupons", headers=MERCHANT_H,
                json={"code": "BIG", "kind": "amount", "value": "5", "min_total": "1000"})
    assert _order(client, "BIG").status_code >= 400
    # 停用
    client.post(f"/shop/{TENANT}/merchant/coupons", headers=MERCHANT_H,
                json={"code": "OFF", "kind": "amount", "value": "5"})
    client.post(f"/shop/{TENANT}/merchant/coupons/OFF/active", headers=MERCHANT_H,
                json={"active": False})
    assert _order(client, "OFF").status_code >= 400


def test_coupon_amount_capped_and_max_uses(shop):
    client, *_ = shop
    client.post(f"/shop/{TENANT}/merchant/coupons", headers=MERCHANT_H,
                json={"code": "A5", "kind": "amount", "value": "5", "max_uses": 1})
    d = _order(client, "A5").json()["data"]
    assert float(d["amount_total"]) == 94.0
    # 次数用尽
    assert _order(client, "A5").status_code >= 400


# ==== merchant-product-content-lane ====


def test_content_change_stage_apply(shop):
    client, *_ = shop
    body = {"kind": "content", "items": [{
        "product_code": "SKU-001", "name": "新标题", "description": "新详情",
        "specs": {"净含量": "550ml"},
        "variants": [{"id": "case", "label": "整箱", "price": "56"}],
        "images": ["https://x.example/a.png", "/shop/svg/b.svg"]}]}
    # 暂存不改线上
    r = client.post(f"/shop/{TENANT}/merchant/changes", headers=MERCHANT_H, json=body)
    assert r.status_code == 201, r.text
    cid = r.json()["data"]["id"]
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["title"] == "零售可售商品"
    # 应用后生效
    ap = client.post(f"/shop/{TENANT}/merchant/changes/{cid}/apply", headers=MERCHANT_H)
    assert ap.json()["data"]["status"] == "applied", ap.text
    card = client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]
    assert card["title"] == "新标题" and card["description"] == "新详情"
    assert card["specs"] == {"净含量": "550ml"}
    assert [v["id"] for v in card["variants"]] == ["case"]
    assert card["images"][0] == "https://x.example/a.png"


def test_content_change_rejects_bad_image(shop):
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/merchant/changes", headers=MERCHANT_H, json={
        "kind": "content", "items": [{"product_code": "SKU-001",
                                      "images": ["javascript:alert(1)"]}]})
    assert r.status_code >= 400, r.text


# ==== storefront-media-rich-content ====


def test_richtext_safe_render():
    from fd_erp_vertical_templates.richtext import render
    h = render("**加厚** 见[说明](https://x.example/a)")
    assert "<strong>加厚</strong>" in h and 'href="https://x.example/a"' in h
    assert "&lt;script&gt;" in render("<script>alert(1)</script>")   # 转义，不执行
    assert "javascript:" not in render("[x](javascript:alert(1))").split("href=")[-1][:16]


def test_media_upload_not_wired(shop):
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/merchant/media", headers=MERCHANT_H,
                    json={"filename": "a.png", "dataBase64": "AAAA"})
    assert r.status_code in (400, 501, 503), r.text


def test_media_rejects_svg(shop):
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/merchant/media", headers=MERCHANT_H,
                    json={"filename": "a.svg", "dataBase64": "AAAA"})
    assert r.status_code >= 400


def test_content_moderation_and_reject_reason(shop):
    client, *_ = shop
    # 超长详情
    r = client.post(f"/shop/{TENANT}/merchant/changes", headers=MERCHANT_H, json={
        "kind": "content", "items": [{"product_code": "SKU-001", "description": "x" * 6000}]})
    assert r.status_code >= 400
    # 脚本字样
    r2 = client.post(f"/shop/{TENANT}/merchant/changes", headers=MERCHANT_H, json={
        "kind": "content", "items": [{"product_code": "SKU-001", "description": "<script>x</script>"}]})
    assert r2.status_code >= 400
    # 驳回带理由
    r3 = client.post(f"/shop/{TENANT}/merchant/changes", headers=MERCHANT_H, json={
        "kind": "content", "items": [{"product_code": "SKU-001", "name": "待审标题"}]})
    cid = r3.json()["data"]["id"]
    d = client.post(f"/shop/{TENANT}/merchant/changes/{cid}/discard", headers=MERCHANT_H,
                    json={"decidedBy": "reviewer", "reason": "标题不合规"})
    assert d.json()["data"]["status"] == "discarded"
    assert d.json()["data"]["reason"] == "标题不合规"


# ==== storefront-live-content-and-buyer-cancel ====


def test_description_html_present(shop):
    client, master, _p, _s = shop
    snap = master.find_by_code("product", "SKU-001")
    master.confirm_request(master.update_entity(
        snap["entity_id"], {"description": "**加厚** 见[源](https://x)"})["request_id"])
    card = client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]
    assert "<strong>加厚</strong>" in card["description_html"]
    assert 'href="https://x"' in card["description_html"]


def test_buyer_cancel_unpaid(shop):
    client, *_ = shop
    ref = _order(client).json()["data"]["order_ref"]
    r = client.post(f"/shop/{TENANT}/orders/{ref}/cancel", json={"reason": "不想要了"})
    assert r.status_code == 200 and r.json()["data"]["status"] == "cancelled", r.text
    # 幂等
    r2 = client.post(f"/shop/{TENANT}/orders/{ref}/cancel")
    assert r2.json()["data"].get("duplicate") is True


def test_buyer_cancel_paid_rejected(shop):
    client, *_ = shop
    d = _order(client).json()["data"]
    ref = d["order_ref"]
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment", headers=MERCHANT_H,
                json={"amount": d["amount_total"], "proofRef": "P1"})
    r = client.post(f"/shop/{TENANT}/orders/{ref}/cancel")
    assert r.status_code >= 400, r.text


# ==== merchant-managed-stock ====


def _set_stock(client, items):
    return client.put(f"/shop/{TENANT}/merchant/stock", headers=MERCHANT_H,
                      json={"items": items})


def test_stock_track_and_decrement(shop):
    client, *_ = shop
    assert _set_stock(client, [{"code": "SKU-001", "qty": 5}]).status_code == 200
    card = client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]
    assert card["stock"] == 5
    d = _order(client, None)
    assert d.status_code == 200, d.text
    assert d.json()["data"]["stock_status"] == "verified"
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["stock"] == 4


def test_stock_insufficient_rejected(shop):
    client, *_ = shop
    _set_stock(client, [{"code": "SKU-001", "qty": 1}])
    body = {"lines": [{"productId": "SKU-001", "qty": 3}],
            "shipTo": {"name": "买家", "phone": "13800000000", "address": "x"}}
    r = client.post(f"/shop/{TENANT}/orders", json=body)
    assert r.status_code >= 400, r.text
    # 未成交不扣库存
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["stock"] == 1


def test_stock_release_on_cancel(shop):
    client, *_ = shop
    _set_stock(client, [{"code": "SKU-001", "qty": 5}])
    body = {"lines": [{"productId": "SKU-001", "qty": 2}],
            "shipTo": {"name": "买家", "phone": "13800000000", "address": "x"}}
    ref = client.post(f"/shop/{TENANT}/orders", json=body).json()["data"]["order_ref"]
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["stock"] == 3
    client.post(f"/shop/{TENANT}/orders/{ref}/cancel")
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["stock"] == 5


def test_stock_untracked_unverified(shop):
    client, *_ = shop
    d = _order(client, None).json()["data"]
    assert d["stock_status"] == "unverified"
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["stock"] is None


# ==== storefront-ops-batch ====


def test_auto_promo_best_tier(shop):
    client, *_ = shop
    for th, red in [("50", "5"), ("80", "30")]:
        client.post(f"/shop/{TENANT}/merchant/promos", headers=MERCHANT_H,
                    json={"threshold": th, "reduce": red})
    # SKU-001 = 99：满足 50 与 80，选立减最大（30）→ 69
    d = _order(client).json()["data"]
    assert float(d["amount_total"]) == 69.0, d
    assert d["promo"]["reduce"] == "30"


def test_promo_not_met(shop):
    client, *_ = shop
    client.post(f"/shop/{TENANT}/merchant/promos", headers=MERCHANT_H,
                json={"threshold": "1000", "reduce": "100"})
    d = _order(client).json()["data"]
    assert float(d["amount_total"]) == 99.0 and not d.get("promo")


def test_promo_then_coupon(shop):
    client, *_ = shop
    client.post(f"/shop/{TENANT}/merchant/promos", headers=MERCHANT_H,
                json={"threshold": "50", "reduce": "10"})
    client.post(f"/shop/{TENANT}/merchant/coupons", headers=MERCHANT_H,
                json={"code": "T10", "kind": "percent", "value": "10"})
    # 99-10=89，再 10% → 80.1
    d = _order(client, "T10").json()["data"]
    assert float(d["amount_total"]) == 80.1, d


def test_stock_reservation_stored_and_released(shop):
    client, *_ = shop
    _set_stock(client, [{"code": "SKU-001", "qty": 5}])
    body = {"lines": [{"productId": "SKU-001", "qty": 2}],
            "shipTo": {"name": "买家", "phone": "1", "address": "x"}}
    ref = client.post(f"/shop/{TENANT}/orders", json=body).json()["data"]["order_ref"]
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["stock"] == 3
    client.post(f"/shop/{TENANT}/orders/{ref}/cancel")
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["stock"] == 5


# ==== storefront-social-proof ====


def test_review_add_and_summary(shop):
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/products/SKU-001/reviews",
                    json={"rating": 5, "text": "很好"})
    assert r.status_code == 201, r.text
    client.post(f"/shop/{TENANT}/products/SKU-001/reviews", json={"rating": 3})
    # 待审不计入
    assert client.get(f"/shop/{TENANT}/products/SKU-001/reviews").json()["data"]["summary"]["count"] == 0
    pend = client.get(f"/shop/{TENANT}/merchant/reviews?status=pending",
                      headers=MERCHANT_H).json()["data"]["reviews"]
    for rv in pend:
        client.post(f"/shop/{TENANT}/merchant/reviews/{rv['id']}/approve", headers=MERCHANT_H)
    got = client.get(f"/shop/{TENANT}/products/SKU-001/reviews").json()["data"]
    assert got["summary"] == {"avg": 4.0, "count": 2}
    assert client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]["rating"]["count"] == 2


def test_review_invalid_rating(shop):
    client, *_ = shop
    for bad in (0, 6, "x"):
        r = client.post(f"/shop/{TENANT}/products/SKU-001/reviews", json={"rating": bad})
        assert r.status_code >= 400, bad


def test_public_promotions(shop):
    client, *_ = shop
    import fd_erp_vertical_api.storefront as _sf
    _sf._RATE_BUCKETS.clear()
    client.post(f"/shop/{TENANT}/merchant/promos", headers=MERCHANT_H,
                json={"threshold": "100", "reduce": "10"})
    got = client.get(f"/shop/{TENANT}/promotions").json()["data"]["promos"]
    assert got and got[0]["reduce"] == "10"


# ==== storefront-store-controls ====


def test_store_closed_blocks_order(shop):
    client, *_ = shop
    assert client.put(f"/shop/{TENANT}/merchant/profile", headers=MERCHANT_H,
                      json={"open": False}).status_code == 200
    body = {"lines": [{"productId": "SKU-001", "qty": 1}],
            "shipTo": {"name": "买家", "phone": "1", "address": "x"}}
    r = client.post(f"/shop/{TENANT}/orders", json=body)
    assert r.status_code >= 400, r.text
    # 重新营业后可下单
    client.put(f"/shop/{TENANT}/merchant/profile", headers=MERCHANT_H, json={"open": True})
    assert client.post(f"/shop/{TENANT}/orders", json=body).status_code == 200


def test_announcement_public_and_buyer_note(shop):
    client, *_ = shop
    client.put(f"/shop/{TENANT}/merchant/profile", headers=MERCHANT_H,
               json={"announcement": "本周六休息"})
    prof = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]
    assert prof["open"] is True and prof["announcement"] == "本周六休息"
    body = {"lines": [{"productId": "SKU-001", "qty": 1}],
            "shipTo": {"name": "买家", "phone": "1", "address": "x"},
            "note": "放门口"}
    ref = client.post(f"/shop/{TENANT}/orders", json=body).json()["data"]["order_ref"]
    got = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert got["buyer_note"] == "放门口"


# ==== storefront-insights-and-favorites ====


def test_sort_sales_and_reports(shop):
    client, master, pricing, _s = shop
    pricing.confirm_rule(pricing.add_rule(_retail_rule(product="SKU-002"))["request_id"])

    def order(code, qty):
        b = {"lines": [{"productId": code, "qty": qty}],
             "shipTo": {"name": "买家", "phone": "1", "address": "x"}}
        return client.post(f"/shop/{TENANT}/orders", json=b).status_code
    assert order("SKU-001", 1) == 200
    assert order("SKU-002", 3) == 200
    ids = [p["productId"] for p in
           client.get(f"/shop/{TENANT}/products?sort=sales").json()["data"]]
    assert ids[0] == "SKU-002", ids
    rep = client.get(f"/shop/{TENANT}/merchant/reports", headers=MERCHANT_H).json()["data"]
    assert rep["top_products"][0]["product"] == "SKU-002"
    assert rep["top_products"][0]["qty"] == 3
    _set_stock(client, [{"code": "SKU-001", "qty": 2}])
    rep2 = client.get(f"/shop/{TENANT}/merchant/reports", headers=MERCHANT_H).json()["data"]
    assert any(x["code"] == "SKU-001" for x in rep2["low_stock"])


def test_orders_csv_export(shop):
    client, *_ = shop
    ref = _order(client).json()["data"]["order_ref"]
    r = client.get(f"/shop/{TENANT}/merchant/orders.csv", headers=MERCHANT_H)
    assert r.status_code == 200 and "text/csv" in r.headers["content-type"]
    assert ref in r.text and r.text.splitlines()[0].startswith("order_ref,")


# ==== storefront-buyer-completion ====


def _shipped_order(client):
    d = _order(client).json()["data"]
    ref = d["order_ref"]
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment", headers=MERCHANT_H,
                json={"amount": d["amount_total"], "proofRef": "P"})
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm", headers=MERCHANT_H)
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/shipment", headers=MERCHANT_H,
                json={"carrier": "顺丰", "trackingNo": "SF-R"})
    return ref


def test_receipt_requires_shipped_then_idempotent(shop):
    client, *_ = shop
    ref = _order(client).json()["data"]["order_ref"]
    assert client.post(f"/shop/{TENANT}/orders/{ref}/receipt").status_code >= 400
    ref2 = _shipped_order(client)
    r = client.post(f"/shop/{TENANT}/orders/{ref2}/receipt")
    assert r.json()["data"]["received"] is True, r.text
    r2 = client.post(f"/shop/{TENANT}/orders/{ref2}/receipt")
    assert r2.json()["data"]["duplicate"] is True
    got = client.get(f"/shop/{TENANT}/orders/{ref2}").json()["data"]
    assert got["fulfillment_state"] == "received"


def test_return_request(shop):
    client, *_ = shop
    d = _order(client).json()["data"]
    ref = d["order_ref"]
    # 未付款拒绝
    assert client.post(f"/shop/{TENANT}/orders/{ref}/return",
                       json={"reason": "x"}).status_code >= 400
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment", headers=MERCHANT_H,
                json={"amount": d["amount_total"], "proofRef": "P"})
    r = client.post(f"/shop/{TENANT}/orders/{ref}/return", json={"reason": "不合适"})
    assert r.json()["data"]["requested"] is True, r.text
    r2 = client.post(f"/shop/{TENANT}/orders/{ref}/return", json={"reason": "again"})
    assert r2.json()["data"]["duplicate"] is True
    got = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert got["return_state"] == "requested" and got["return_reason"] == "不合适"


def test_sort_rating(shop):
    client, *_ = shop
    import fd_erp_vertical_api.storefront as _sf
    _sf._RATE_BUCKETS.clear()
    # SKU-001 一条 5 星（需批准），SKU-002 无评价
    rv = client.post(f"/shop/{TENANT}/products/SKU-001/reviews", json={"rating": 5}).json()["data"]
    client.post(f"/shop/{TENANT}/merchant/reviews/{rv['id']}/approve", headers=MERCHANT_H)
    ids = [p["productId"] for p in
           client.get(f"/shop/{TENANT}/products?sort=rating").json()["data"]]
    assert ids and ids[0] == "SKU-001", ids


# ==== storefront-business-hours ====


def test_shop_hours_is_open(tmp_path):
    from datetime import datetime
    from fd_erp_vertical_templates.shop_profile import ShopProfile
    sp = ShopProfile("t", tmp_path)
    # 周三 10:00；设周一-周五 09:00-18:00
    wed10 = datetime(2026, 12, 2, 10, 0)   # 2026-12-02 是周三
    sp.set(hours={"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "18:00"})
    assert sp.is_open(wed10) is True
    assert sp.is_open(datetime(2026, 12, 2, 8, 0)) is False
    assert sp.is_open(datetime(2026, 12, 6, 10, 0)) is False   # 周日
    sp.set(open=False)
    assert sp.is_open(wed10) is False
    sp.set(open=True, hours=None)
    assert sp.is_open(wed10) is True


# ==== storefront-return-loop ====


def test_return_decision(shop):
    client, *_ = shop
    d = _order(client).json()["data"]
    ref = d["order_ref"]
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment", headers=MERCHANT_H,
                json={"amount": d["amount_total"], "proofRef": "P"})
    client.post(f"/shop/{TENANT}/orders/{ref}/return", json={"reason": "不合适"})
    r = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/return/decide",
                    headers=MERCHANT_H, json={"decision": "approved", "reason": "同意"})
    assert r.json()["data"]["state"] == "approved", r.text
    got = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert got["return_state"] == "approved" and got["return_reason"] == "同意"
    r2 = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/return/decide",
                     headers=MERCHANT_H, json={"decision": "rejected"})
    assert r2.json()["data"]["duplicate"] is True
    # 非法决定
    bad = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/return/decide",
                      headers=MERCHANT_H, json={"decision": "maybe"})
    assert bad.status_code >= 400


def test_review_image_validation(shop):
    client, *_ = shop
    ok = client.post(f"/shop/{TENANT}/products/SKU-001/reviews",
                     json={"rating": 5, "image": "https://x/y.png"})
    assert ok.status_code == 201
    bad = client.post(f"/shop/{TENANT}/products/SKU-001/reviews",
                      json={"rating": 5, "image": "javascript:alert(1)"})
    assert bad.status_code >= 400


# ==== storefront-ops-hygiene ====


def test_merchant_reply_review(shop):
    client, *_ = shop
    rid = client.post(f"/shop/{TENANT}/products/SKU-001/reviews",
                      json={"rating": 4}).json()["data"]["id"]
    client.post(f"/shop/{TENANT}/merchant/reviews/{rid}/approve", headers=MERCHANT_H)
    r = client.post(f"/shop/{TENANT}/merchant/reviews/{rid}/reply", headers=MERCHANT_H,
                    json={"text": "谢谢反馈"})
    assert r.json()["ok"] is True
    items = client.get(f"/shop/{TENANT}/products/SKU-001/reviews").json()["data"]["items"]
    assert any(it.get("merchant_reply") == "谢谢反馈" for it in items)


def test_select_stale_unpaid():
    import sys
    sys.path.insert(0, "scripts")
    from close_stale_unpaid import select_stale
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    old = (now - timedelta(hours=30)).isoformat()
    young = (now - timedelta(hours=2)).isoformat()
    orders = [
        {"order_ref": "SO-OLD", "status": "pending", "payment_state": "awaiting_payment", "ordered_at": old},
        {"order_ref": "SO-YOUNG", "status": "pending", "payment_state": "awaiting_payment", "ordered_at": young},
        {"order_ref": "SO-PAID", "status": "confirmed", "payment_state": "received", "ordered_at": old},
    ]
    assert select_stale(orders, 24, now) == ["SO-OLD"]


# ==== storefront-ops-polish ====


def test_merchant_orders_q_filter(shop):
    client, *_ = shop
    ref = _order(client).json()["data"]["order_ref"]
    # 按单号
    r = client.get(f"/shop/{TENANT}/merchant/orders?q={ref}", headers=MERCHANT_H).json()
    assert [x["order_ref"] for x in r["data"]] == [ref]
    # 按电话（fixture 下单用 13800000000）
    r2 = client.get(f"/shop/{TENANT}/merchant/orders?q=13800000000", headers=MERCHANT_H).json()
    assert any(x["order_ref"] == ref for x in r2["data"])
    # 不命中
    r3 = client.get(f"/shop/{TENANT}/merchant/orders?q=zzz-no-hit", headers=MERCHANT_H).json()
    assert r3["data"] == []


def test_review_multi_images(shop):
    client, *_ = shop
    ok = client.post(f"/shop/{TENANT}/products/SKU-001/reviews",
                     json={"rating": 5, "images": ["https://x/a.png", "/shop-api/x/b.png"]})
    assert ok.status_code == 201
    imgs = ok.json()["data"]["images"]
    assert imgs == ["https://x/a.png", "/shop-api/x/b.png"]
    bad = client.post(f"/shop/{TENANT}/products/SKU-001/reviews",
                      json={"rating": 5, "images": ["https://a", "https://b", "https://c", "https://d"]})
    assert bad.status_code >= 400


# ==== storefront-recovery-and-rating ====


def test_order_lookup(shop):
    client, *_ = shop
    import fd_erp_vertical_api.storefront as _sf
    _sf._RATE_BUCKETS.clear()
    ref = _order(client).json()["data"]["order_ref"]
    ok = client.post(f"/shop/{TENANT}/orders/lookup",
                     json={"phone": "13800000000", "name": "买家"}).json()["data"]
    assert ref in [o["order_ref"] for o in ok["orders"]]
    assert "address" not in (ok["orders"][0] if ok["orders"] else {})
    bad = client.post(f"/shop/{TENANT}/orders/lookup",
                      json={"phone": "13800000000", "name": "别人"}).json()["data"]
    assert bad["orders"] == []


def test_shop_rating(shop):
    client, *_ = shop
    rid = client.post(f"/shop/{TENANT}/products/SKU-001/reviews",
                      json={"rating": 4}).json()["data"]["id"]
    client.post(f"/shop/{TENANT}/merchant/reviews/{rid}/approve", headers=MERCHANT_H)
    r = client.get(f"/shop/{TENANT}/rating").json()["data"]
    assert r["count"] >= 1 and r["avg"] is not None


# ==== storefront-shop-policies ====


def test_shop_policies_api(shop):
    client, *_ = shop
    r = client.put(f"/shop/{TENANT}/merchant/profile", headers=MERCHANT_H,
                   json={"about": "**好店**", "shipping_policy": "顺丰包邮",
                         "returns_policy": "7 天无理由"})
    assert r.status_code == 200, r.text
    prof = client.get(f"/shop/{TENANT}/storefront-profile").json()["data"]
    assert prof["about"] == "**好店**"
    assert prof["shipping_policy"] == "顺丰包邮"
    assert prof["returns_policy"] == "7 天无理由"


def test_shop_policy_too_long(tmp_path):
    from fd_erp_vertical_templates.shop_profile import ShopProfile
    sp = ShopProfile("t", tmp_path)
    try:
        sp.set(about="x" * 2001)
        assert False, "should reject"
    except Exception as exc:
        assert "2000" in str(exc)


# ==== storefront-stock-alert ====


def test_low_stock_message_format():
    import sys
    sys.path.insert(0, "scripts")
    from storefront_low_stock_alert import format_message
    msg = format_message("acme", [{"code": "SKU-1", "qty": 2}], 5)
    assert "acme" in msg and "SKU-1(2)" in msg


# ==== storefront-shipping-fee ====


def test_shipping_fee_added_and_free_over(shop):
    client, *_ = shop
    client.put(f"/shop/{TENANT}/merchant/profile", headers=MERCHANT_H,
               json={"shipping_fee": "8", "free_shipping_over": "100"})
    # SKU-001=99 未达 100 → 收 8
    d1 = _order(client).json()["data"]
    assert float(d1["shipping_fee"]) == 8.0 and float(d1["amount_total"]) == 107.0
    # 两件 198 达门槛 → 免运费
    body = {"lines": [{"productId": "SKU-001", "qty": 2}],
            "shipTo": {"name": "买家", "phone": "1", "address": "x"}}
    d2 = client.post(f"/shop/{TENANT}/orders", json=body).json()["data"]
    assert float(d2["shipping_fee"]) == 0.0 and float(d2["amount_total"]) == 198.0
    # 查单回显 shipping_fee
    got = client.get(f"/shop/{TENANT}/orders/{d1['order_ref']}").json()["data"]
    assert float(got["shipping_fee"]) == 8.0


def test_shipping_default_zero(shop):
    client, *_ = shop
    d = _order(client).json()["data"]
    assert float(d["shipping_fee"]) == 0.0 and float(d["amount_total"]) == 99.0


# ==== storefront-qa-and-picklist ====


def test_product_qa_flow(shop):
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/products/SKU-001/questions",
                    json={"question": "有货吗？"})
    assert r.status_code == 201, r.text
    qid = r.json()["data"]["id"]
    # 待审不公开
    public = client.get(f"/shop/{TENANT}/products/SKU-001/questions").json()["data"]["questions"]
    assert public == []
    # 商家回答即公开
    client.post(f"/shop/{TENANT}/merchant/questions/{qid}/answer", headers=MERCHANT_H,
                json={"answer": "现货，今天发"})
    public = client.get(f"/shop/{TENANT}/products/SKU-001/questions").json()["data"]["questions"]
    assert public and public[0]["answer"] == "现货，今天发"


def test_order_read_masks_phone(shop):
    """storefront-privacy：匿名自查读面脱敏电话，不返回完整号码。"""
    client, *_ = shop
    ref = _order(client).json()["data"]["order_ref"]
    d = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert d["shipped_to"]["phone"] == "138****0000"


# ==== storefront-refund-closure ====


def test_refund_state(shop):
    client, *_ = shop
    d = _order(client).json()["data"]
    ref = d["order_ref"]
    assert client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]["refund_state"] == "none"
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment", headers=MERCHANT_H,
                json={"amount": d["amount_total"], "proofRef": "P"})
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/refund", headers=MERCHANT_H,
                json={"amount": "30", "proofRef": "R1"})
    assert client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]["refund_state"] == "refunded_partial"
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/refund", headers=MERCHANT_H,
                json={"amount": "69", "proofRef": "R2"})
    got = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert got["refund_state"] == "refunded"


# ==== storefront-daily-digest ====


def test_daily_digest_summary():
    import sys
    sys.path.insert(0, "scripts")
    from storefront_daily_digest import summarize
    orders = [
        {"ordered_at": "2026-12-01", "amount_total": "100", "currency": "CNY",
         "payment_state": "received", "status": "confirmed"},
        {"ordered_at": "2026-12-01", "amount_total": "50", "currency": "CNY",
         "payment_state": "awaiting_payment", "status": "pending"},
        {"ordered_at": "2026-11-30", "amount_total": "999", "currency": "CNY",
         "payment_state": "received", "status": "confirmed"},
    ]
    msg = summarize("acme", orders, [{"code": "A"}], [{"product": "A", "qty": 2}], "2026-12-01")
    assert "订单 2 笔" in msg and "150" in msg and "低库存 1" in msg and "今日无订单" not in msg


# ==== storefront-bundles ====


def test_bundle_reserves_components(shop):
    client, master, pricing, _s = shop
    pricing.confirm_rule(pricing.add_rule(_retail_rule(product="SKU-002"))["request_id"])
    snap = master.find_by_code("product", "SKU-001")
    master.confirm_request(master.update_entity(
        snap["entity_id"],
        {"components": [{"product_code": "SKU-002", "qty": 2}]})["request_id"])
    _set_stock(client, [{"code": "SKU-002", "qty": 5}])
    d = _order(client).json()["data"]
    assert d["lines"][0].get("components") == [{"product_code": "SKU-002", "qty": 2}]
    assert client.get(f"/shop/{TENANT}/products/SKU-002").json()["data"]["stock"] == 3
    # 组成不足：要 2×3=6 > 3
    body = {"lines": [{"productId": "SKU-001", "qty": 3}],
            "shipTo": {"name": "买家", "phone": "1", "address": "x"}}
    assert client.post(f"/shop/{TENANT}/orders", json=body).status_code >= 400
    # 取消回补组件
    client.post(f"/shop/{TENANT}/orders/{d['order_ref']}/cancel")
    assert client.get(f"/shop/{TENANT}/products/SKU-002").json()["data"]["stock"] == 5


def test_content_accepts_components(shop):
    client, *_ = shop
    r = client.post(f"/shop/{TENANT}/merchant/changes", headers=MERCHANT_H, json={
        "kind": "content", "items": [{"product_code": "SKU-001",
                                      "components": [{"product_code": "SKU-002", "qty": 2}]}]})
    assert r.status_code == 201, r.text
    cid = r.json()["data"]["id"]
    client.post(f"/shop/{TENANT}/merchant/changes/{cid}/apply", headers=MERCHANT_H)
    card = client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]
    assert card["components"] == [{"product_code": "SKU-002", "qty": 2}]


# ==== storefront-traffic-attribution ====


def test_event_source_and_report(shop):
    client, *_ = shop
    import fd_erp_vertical_api.storefront as _sf
    _sf._RATE_BUCKETS.clear()
    client.post(f"/shop/{TENANT}/events",
                json={"kind": "page_view", "session": "s1", "src": "www.example.com"})
    client.post(f"/shop/{TENANT}/events",
                json={"kind": "page_view", "session": "s2"})
    rep = client.get(f"/shop/{TENANT}/merchant/reports", headers=MERCHANT_H).json()["data"]
    srcs = {x["src"]: x["views"] for x in rep["sources"]}
    assert srcs.get("example.com") == 1
    assert srcs.get("direct") == 1


# ==== storefront-ops-insights ====


def test_reports_coupon_promo_usage(shop):
    client, *_ = shop
    client.post(f"/shop/{TENANT}/merchant/coupons", headers=MERCHANT_H,
                json={"code": "INS10", "kind": "percent", "value": "10"})
    client.post(f"/shop/{TENANT}/merchant/promos", headers=MERCHANT_H,
                json={"threshold": "50", "reduce": "5"})
    _order(client, "INS10")
    rep = client.get(f"/shop/{TENANT}/merchant/reports", headers=MERCHANT_H).json()["data"]
    assert any(c["code"] == "INS10" and c["count"] >= 1 for c in rep["coupons"])
    assert rep["promos"] and rep["promos"][0]["count"] >= 1


def test_variant_stock_exposed(shop):
    client, master, _p, _s = shop
    snap = master.find_by_code("product", "SKU-001")
    master.confirm_request(master.update_entity(
        snap["entity_id"], {"variants": [{"id": "v1", "label": "款1", "price": "88"}]})["request_id"])
    _set_stock(client, [{"code": "SKU-001", "variant_id": "v1", "qty": 0}])
    card = client.get(f"/shop/{TENANT}/products/SKU-001").json()["data"]
    v = card["variants"][0]
    assert v["id"] == "v1" and v["stock"] == 0


# ==== storefront-order-timeline ====


def test_order_timeline(shop):
    client, *_ = shop
    d = _order(client).json()["data"]
    ref = d["order_ref"]
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/payment", headers=MERCHANT_H,
                json={"amount": d["amount_total"], "proofRef": "P"})
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm", headers=MERCHANT_H)
    client.post(f"/shop/{TENANT}/merchant/orders/{ref}/shipment", headers=MERCHANT_H,
                json={"carrier": "顺丰", "trackingNo": "SF-T"})
    got = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    kinds = [t["kind"] for t in got["timeline"]]
    assert "order:proposed" in kinds and "payment_received" in kinds
    assert "shipment" in kinds
    ship = next(t for t in got["timeline"] if t["kind"] == "shipment")
    assert ship["tracking_no"] == "SF-T"
    blob = json.dumps(got["timeline"], ensure_ascii=False)
    assert "grant_jti" not in blob and "budget" not in blob


# ==== storefront-audit-and-export ====


def test_stock_history(shop):
    client, *_ = shop
    _set_stock(client, [{"code": "SKU-001", "qty": 5}])
    ref = _order(client).json()["data"]["order_ref"]
    client.post(f"/shop/{TENANT}/orders/{ref}/cancel")
    hist = client.get(f"/shop/{TENANT}/merchant/stock/history?code=SKU-001",
                      headers=MERCHANT_H).json()["data"]["history"]
    kinds = [h["kind"] for h in hist]
    assert "set" in kinds and "reserve" in kinds and "release" in kinds


# ==== storefront-final-polish ====


def test_reports_cancellations(shop):
    client, *_ = shop
    ref = _order(client).json()["data"]["order_ref"]
    client.post(f"/shop/{TENANT}/orders/{ref}/cancel", json={"reason": "不想要了"})
    rep = client.get(f"/shop/{TENANT}/merchant/reports", headers=MERCHANT_H).json()["data"]
    assert any(c["reason"] == "不想要了" for c in rep["cancellations"])


# ==== storefront-infra-wiring ====


def test_order_email_validation(shop):
    client, *_ = shop
    body = {"lines": [{"productId": "SKU-001", "qty": 1}],
            "shipTo": {"name": "买家", "phone": "1", "address": "x", "email": "bad"}}
    assert client.post(f"/shop/{TENANT}/orders", json=body).status_code >= 400
    body["shipTo"]["email"] = "buyer@example.com"
    r = client.post(f"/shop/{TENANT}/orders", json=body)
    assert r.status_code == 200, r.text
    ref = r.json()["data"]["order_ref"]
    # 邮箱存进订单事实（由订单读面暴露的 ship_to 间接可见：走 merchant CSV 或 timeline 均可）
    got = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert got["order_ref"] == ref


# ==== storefront-infra-wiring: tracking interface ====


def test_tracking_not_configured_and_stub(shop, monkeypatch):
    client, *_ = shop
    ref = _shipped_order(client)
    got = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert got["tracking_state"] == "not_configured" and got["tracking_events"] == []
    import fd_erp_vertical_api.tracking as tr

    class Stub:
        def query(self, carrier, tracking_no):
            return [{"time": "2026-12-01T10:00:00", "status": "运输中", "desc": "已揽收"}]
    monkeypatch.setattr(tr, "provider", lambda s: Stub())
    got2 = client.get(f"/shop/{TENANT}/orders/{ref}").json()["data"]
    assert got2["tracking_state"] == "ok" and got2["tracking_events"][0]["status"] == "运输中"


# ---- storefront-payment-integrity ----

def _new_order(client, qty=1):
    return client.post(f"/shop/{TENANT}/orders",
                       json={"lines": [{"productId": "SKU-001", "qty": qty}],
                             "shipTo": SHIP}, headers={}).json()["data"]


def test_confirm_requires_full_payment(shop):
    """部分到账 → partial 且不可确认；补足后 → received 且可确认。"""
    client, *_ = shop
    ref = _new_order(client)["order_ref"]
    part = client.post(f"/shop/{TENANT}/orders/{ref}/payment",
                       json={"amount": "1", "proofRef": "bank-part"}, headers=MERCHANT_H)
    assert part.status_code == 200, part.text
    got = client.get(f"/shop/{TENANT}/orders/{ref}", headers={}).json()["data"]
    assert got["payment_state"] == "partial"
    blocked = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm",
                          headers=MERCHANT_H)
    assert blocked.status_code == 409, blocked.text
    rest = client.post(f"/shop/{TENANT}/orders/{ref}/payment",
                       json={"amount": "98", "proofRef": "bank-rest"}, headers=MERCHANT_H)
    assert rest.status_code == 200, rest.text
    ok = client.post(f"/shop/{TENANT}/merchant/orders/{ref}/confirm", headers=MERCHANT_H)
    assert ok.status_code == 200, ok.text
    after = client.get(f"/shop/{TENANT}/orders/{ref}", headers={}).json()["data"]
    assert after["payment_state"] == "received"


def test_paypal_capture_rejects_unbound_receipt(shop):
    """捕获的 paypalOrderId 不是为本单创建的 → 拒绝且不登记到账（不触网）。"""
    client, *_ = shop
    ref = _new_order(client)["order_ref"]
    r = client.post(f"/shop/{TENANT}/orders/{ref}/payment/paypal/capture",
                    json={"paypalOrderId": "NOT-BOUND-FOR-THIS-ORDER"}, headers={})
    assert r.status_code == 409, r.text
    events = client.app.state.drivers.orders._events()
    assert not any(e.get("record") == "payment_received" and e.get("order_ref") == ref
                   for e in events)


def test_paypal_capture_rejected_after_cancel(shop):
    """已取消订单不可捕获收款。"""
    client, *_ = shop
    ref = _new_order(client)["order_ref"]
    client.post(f"/shop/{TENANT}/orders/{ref}/cancel", headers={})
    r = client.post(f"/shop/{TENANT}/orders/{ref}/payment/paypal/capture",
                    json={"paypalOrderId": "X"}, headers={})
    assert r.status_code == 409, r.text
