#!/usr/bin/env python3
"""店面最小种子：商品 + 零售渠道池 + 零售价（幂等）。

开一家只剩"店面"的租户时用它把可售商品铺起来：两条商品、一个零售渠道可见池、
两条零售价规则。幂等：按 code / (product, channel) 判存在，已存在即跳过。

用法（在 ERP 容器内跑；ERP_TENANT_ID / ERP_RETAIL_CHANNEL / ERP_API_DATA_DIR 已在 env）：
    python3 scripts/seed_storefront.py
    python3 scripts/seed_storefront.py --check     # 只报现状

边界：只写主数据与取价规则（data_dir 事件档），不碰内核库、不占信用额度。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fd_erp_vertical_templates.masterdata import MasterData  # noqa: E402
from fd_erp_vertical_templates.pricing import PricingRuleBook  # noqa: E402

from fd_erp_vertical_api.config import Settings  # noqa: E402

PRODUCTS = (
    ("SKU-SHOP-001", "矿泉水 550ml", "饮品", "10", "128"),
    ("SKU-SHOP-002", "苏打水 380ml", "饮品", "8", "66"),
)
RETAIL_DAY = {"valid_from": "2026-01-01", "valid_to": "2099-12-31"}


def _ensure_product(master: MasterData, code: str, name: str, cat: str, base: str) -> str:
    if master.find_by_code("product", code) is not None:
        return "exists"
    req = master.create_entity("product", {
        "code": code, "name": name, "category": cat, "base_price": base,
        "units": [{"unit": "件", "kind": "base", "rate": "1"}]})
    master.confirm_request(req["request_id"])
    return "created"


def _ensure_pool(master: MasterData, channel: str, codes: list[str]) -> str:
    pool = next((e for e in master.list_entities("product_pool")
                 if (e.get("payload") or {}).get("name") == "店面零售池"), None)
    if pool is None:
        req = master.create_entity("product_pool", {
            "name": "店面零售池", "visibility": "authorized", "org_path": "/零售",
            "product_codes": codes})
        master.confirm_request(req["request_id"])
        pool = master.get_entity(req.get("entity_id"))
    if pool is None:
        return "missing"
    master.confirm_request(
        master.authorize_pool(pool["entity_id"], channels=[channel])["request_id"])
    return "ok"


def _ensure_price(pricing: PricingRuleBook, tenant: str, channel: str,
                  code: str, price: str) -> str:
    rules = pricing.confirmed_rules(layer="retail")
    hit = next((r for r in rules
                if (r.get("layer") == "retail"
                    and (r.get("scope") or {}).get("product_code") == code
                    and (r.get("scope") or {}).get("channel_id") == channel)), None)
    if hit is not None:
        return "exists"
    req = pricing.add_rule({"layer": "retail",
                            "scope": {"product_code": code, "channel_id": channel},
                            "price": price, **RETAIL_DAY,
                            "rate_source": f"retail/price-list/{tenant}/v1"})
    pricing.confirm_rule(req["request_id"])
    return "created"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="店面最小种子（幂等）")
    ap.add_argument("--check", action="store_true", help="只报现状，不写")
    args = ap.parse_args(argv)

    settings = Settings.from_env()
    channel = settings.retail_channel
    if not channel:
        print("判不出：ERP_RETAIL_CHANNEL 未配置（店面关闭）")
        return 2
    master = MasterData(settings.tenant_id, settings.data_path())
    pricing = PricingRuleBook(settings.tenant_id, settings.data_path(), master)

    rows: list[dict] = []
    if not args.check:
        for code, name, cat, base, _price in PRODUCTS:
            rows.append({"what": f"product:{code}",
                         "result": _ensure_product(master, code, name, cat, base)})
        rows.append({"what": "pool", "result": _ensure_pool(
            master, channel, [p[0] for p in PRODUCTS])})
        for code, _n, _c, _b, price in PRODUCTS:
            rows.append({"what": f"retail-price:{code}",
                         "result": _ensure_price(pricing, settings.tenant_id,
                                                 channel, code, price)})
    for row in rows:
        print(f"{row['what']}: {row['result']}")
    print(f"tenant={settings.tenant_id} channel={channel} "
          f"products={len(PRODUCTS)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
