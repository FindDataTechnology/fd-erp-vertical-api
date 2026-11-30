#!/usr/bin/env python3
"""低库存外部提醒（change storefront-stock-alert）。

定时读者：读 /merchant/reports 的低库存（可售≤阈值），有则推 Mattermost webhook，无则不打扰。
四态退码：0 完成 / 1 推送失败 / 2 判不出（连不上 ERP）/ 3 跳过（缺 webhook）。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request


def format_message(tenant: str, low: list[dict], threshold: int) -> str:
    items = "、".join(f"{x.get('code')}({x.get('qty')})" for x in low[:20])
    return f"⚠ 库存预警 · {tenant}：{len(low)} 项可售≤{threshold}：{items}"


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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="低库存外部提醒")
    ap.add_argument("--base", required=True)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--token", default="")
    ap.add_argument("--webhook", default="")
    ap.add_argument("--threshold", type=int, default=5)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if not args.token:
        print("3 跳过：缺商家令牌")
        return 3
    if not args.webhook and not args.dry_run:
        print("3 跳过：缺 webhook")
        return 3
    url = f"{args.base.rstrip('/')}/shop/{args.tenant}/merchant/reports"
    try:
        body = _get(url, args.token, args.tenant)
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"2 判不出：请求失败 {exc}")
        return 2
    if not body.get("ok"):
        print(f"2 判不出：报表返回 {body.get('error')}")
        return 2
    low = [x for x in (body.get("data") or {}).get("low_stock") or []
           if int(x.get("qty") or 0) <= args.threshold]
    if not low:
        print("无低库存，不打扰")
        return 0
    msg = format_message(args.tenant, low, args.threshold)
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
