#!/usr/bin/env python3
"""每日经营汇总（change storefront-daily-digest）。

汇总当日订单（数量/金额/待付款/已取消）、低库存数、热销前 3，推送到 Mattermost。
四态退码：0 完成 / 1 推送失败 / 2 判不出 / 3 跳过（缺 webhook）。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import date


def _get(url: str, token: str, tenant: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, headers={
        "X-ERP-Merchant-Token": token, "X-ERP-Tenant": tenant})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _post(url: str, body: dict, timeout: int = 15) -> int:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def summarize(tenant: str, orders: list[dict], low: list[dict],
              top: list[dict], today: str) -> str:
    day_orders = [o for o in orders if str(o.get("ordered_at") or "") == today]
    cur = day_orders[0].get("currency") if day_orders else "CNY"
    revenue = sum(float(o.get("amount_total") or 0) for o in day_orders
                  if o.get("status") != "cancelled")
    paid = sum(1 for o in day_orders if o.get("payment_state") == "received")
    unpaid = sum(1 for o in day_orders
                 if o.get("payment_state") != "received" and o.get("status") != "cancelled")
    cancelled = sum(1 for o in day_orders if o.get("status") == "cancelled")
    lines = [f"📊 每日经营 · {tenant} · {today}"]
    if not day_orders:
        lines.append("今日无订单。")
    else:
        lines.append(f"订单 {len(day_orders)} 笔 / 金额 {round(revenue, 2)} {cur}"
                     f"（到账 {paid}，待付款 {unpaid}，取消 {cancelled}）")
    lines.append(f"低库存 {len(low)} 项")
    if top:
        lines.append("热销：" + "；".join(
            f"{t.get('product')} x{t.get('qty')}" for t in top[:3]))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="每日经营汇总")
    ap.add_argument("--base", required=True)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--token", default="")
    ap.add_argument("--webhook", default="")
    ap.add_argument("--today", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if not args.token:
        print("3 跳过：缺商家令牌")
        return 3
    if not args.webhook and not args.dry_run:
        print("3 跳过：缺 webhook")
        return 3
    base = args.base.rstrip("/")
    shop = f"{base}/shop/{args.tenant}"
    try:
        orders, offset = [], 0
        while True:
            b = _get(f"{shop}/merchant/orders?limit=500&offset={offset}",
                     args.token, args.tenant)
            if not b.get("ok"):
                print(f"2 判不出：订单读面 {b.get('error')}")
                return 2
            orders.extend(b.get("data") or [])
            if not b.get("truncated") or len(orders) >= 5000:
                break
            offset += 500
        rep = _get(f"{shop}/merchant/reports", args.token, args.tenant)
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"2 判不出：请求失败 {exc}")
        return 2
    low = (rep.get("data") or {}).get("low_stock") or []
    top = (rep.get("data") or {}).get("top_products") or []
    msg = summarize(args.tenant, orders, low, top, args.today or date.today().isoformat())
    print(msg)
    if args.dry_run:
        return 0
    try:
        st = _post(args.webhook, {"text": msg})
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"1 推送失败：{exc}")
        return 1
    if st >= 300:
        print(f"1 推送失败：HTTP {st}")
        return 1
    print("已推送")
    return 0


if __name__ == "__main__":
    sys.exit(main())
