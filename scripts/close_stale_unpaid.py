#!/usr/bin/env python3
"""关闭超时未付款的预付单并释放库存（change storefront-ops-hygiene）。

定时读者（CronJob）跑：拉商家订单 → 选 status=pending 且未到账且 ordered_at 早于 now-TTL →
调商家取消（既有取消会释放预占库存）。幂等；已到账/已确认不动。

用法：
  python3 close_stale_unpaid.py --base http://fd-erp-vertical-api --tenant acme \
      --token "$ERP_MERCHANT_TOKEN" [--ttl-hours 24] [--dry-run]
退出码：0 完成 / 1 有取消失败 / 2 判不出（连不上）/ 3 跳过（缺令牌）。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone


def _req(method: str, url: str, token: str, tenant: str,
         body: dict | None = None, timeout: int = 20) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"X-ERP-Merchant-Token": token, "X-ERP-Tenant": tenant}
    if data:
        headers["content-type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except json.JSONDecodeError:
            return e.code, {}
    except (urllib.error.URLError, TimeoutError) as e:
        raise SystemExit(f"2 判不出：连不上 {url}（{e}）")


def select_stale(orders: list[dict], ttl_hours: float,
                 now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=ttl_hours)
    out = []
    for o in orders:
        if o.get("status") != "pending":
            continue
        if o.get("payment_state") == "received":
            continue
        day = str(o.get("ordered_at") or "")
        try:
            dt = datetime.fromisoformat(day.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt < cutoff:
            out.append(str(o.get("order_ref")))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="关闭超时未付款预付单")
    ap.add_argument("--base", required=True)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--token", default="")
    ap.add_argument("--ttl-hours", type=float, default=24)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if not args.token:
        print("3 跳过：缺商家令牌")
        return 3
    base = args.base.rstrip("/")
    shop = f"{base}/shop/{args.tenant}"
    orders: list[dict] = []
    offset = 0
    while True:
        st, body = _req("GET", f"{shop}/merchant/orders?limit=500&offset={offset}",
                        args.token, args.tenant)
        if st != 200 or not body.get("ok"):
            print(f"2 判不出：订单读面返回 {st}")
            return 2
        orders.extend(body.get("data") or [])
        if not body.get("truncated") or len(orders) >= 5000:
            break
        offset += 500
    refs = select_stale(orders, args.ttl_hours)
    print(f"待关闭未付款单：{len(refs)} 笔")
    if args.dry_run:
        for r in refs:
            print("  dry-run", r)
        return 0
    failed = 0
    for ref in refs:
        st, body = _req("POST", f"{shop}/merchant/orders/{ref}/cancel",
                        args.token, args.tenant, {"reason": "timeout-unpaid"})
        ok = st == 200 and body.get("ok")
        print(f"  {'ok' if ok else 'x '} {ref} {st}")
        if not ok:
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
