#!/usr/bin/env python3
"""零售闭环链探针（change retail-loop-hardening）。

模拟真实买家与商家，串起**零售全环**并对真实环境求值：
  1 发现/目录：店目录与商品可读（取到可售商品）
  2 下单：匿名提交预付单，回执有订单号与金额
  3 到账：商家令牌登记到账（received=true）
  4 确认：商家确认（status=confirmed）
  5 发货：商家登记承运商+运单号（shipped=true）
  6 查单：买家凭单号读到同一运单号（闭环闭合）

判据一律取响应体字段，不以 HTTP 200 了事。四态退出码：
  0 全通 / 1 有名有姓的失败（点名哪步）/ 2 判不出（连不上/无输入）/ 3 跳过（无可售商品或缺令牌）。

⚠️ 会在目标店真下单并走完到账/确认/发货（不可逆），故默认只对**测试店**用；
探针单以 `ship_to.name` 前缀「链路探针」可识别。不要对展示店反复跑（会累积已发货单）。

用法：
  python3 fd-erp/tools/retail_loop_probe.py --base https://erp.finddatatech.cloud/shop-api \
      --tenant shop_example --merchant-token "$ERP_MERCHANT_TOKEN" [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
import uuid

PROBE_BUYER = {"name": "链路探针", "phone": "13800000066", "address": "探针地址，勿发"}
CARRIER = "探针承运"
TRACKING = "PROBE-" + uuid.uuid4().hex[:10].upper()


def _req(method: str, url: str, body: dict | None = None,
         headers: dict | None = None, timeout: int = 20) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    h = {"content-type": "application/json"} if data else {}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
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


def probe(base: str, tenant: str, merchant_token: str) -> dict:
    base = base.rstrip("/")
    steps: list[dict] = []
    shop = f"{base}/shop/{tenant}"
    merchant = {"X-ERP-Merchant-Token": merchant_token, "X-ERP-Tenant": tenant}

    # 1 目录
    status, cat = _req("GET", f"{shop}/products?limit=5")
    items = [p for p in (cat.get("data") or []) if p.get("productId")]
    ok1 = status == 200 and bool(items)
    steps.append({"step": "1-catalog", "ok": ok1, "status": status,
                  "count": len(items),
                  **({} if ok1 else {"reason": cat.get("error") or "无可售商品"})})
    if not ok1:
        return {"ok": False, "skip": True, "steps": steps}
    code = items[0]["productId"]

    # 2 下单
    status, made = _req("POST", f"{shop}/orders",
                        {"lines": [{"productId": code, "qty": 1}],
                         "shipTo": PROBE_BUYER},
                        {"idempotency-key": f"retail-probe-{uuid.uuid4().hex[:10]}"})
    view = made.get("data") or {}
    ref = view.get("order_ref") or ""
    amount = str(view.get("amount_total") or "")
    ok2 = (status in (200, 201) and ref.startswith("SO-") and amount)
    steps.append({"step": "2-order", "ok": ok2, "status": status, "order_ref": ref,
                  "amount": amount,
                  **({} if ok2 else {"reason": made.get("error") or made})})
    if not ok2:
        return {"ok": False, "steps": steps}

    # 3 到账
    status, paid = _req("POST", f"{shop}/merchant/orders/{ref}/payment",
                        {"amount": amount, "proofRef": f"probe-{ref}"}, merchant)
    ok3 = status == 200 and (paid.get("data") or {}).get("received") is True
    steps.append({"step": "3-payment", "ok": ok3, "status": status,
                  **({} if ok3 else {"reason": paid.get("error") or paid})})

    # 4 确认
    status, conf = _req("POST", f"{shop}/merchant/orders/{ref}/confirm", None, merchant)
    ok4 = status == 200 and (conf.get("data") or {}).get("status") == "confirmed"
    steps.append({"step": "4-confirm", "ok": ok4, "status": status,
                  **({} if ok4 else {"reason": conf.get("error") or conf})})

    # 5 发货
    status, ship = _req("POST", f"{shop}/merchant/orders/{ref}/shipment",
                        {"carrier": CARRIER, "trackingNo": TRACKING}, merchant)
    ok5 = status == 200 and (ship.get("data") or {}).get("shipped") is True
    steps.append({"step": "5-shipment", "ok": ok5, "status": status,
                  **({} if ok5 else {"reason": ship.get("error") or ship})})

    # 6 查单（买家视角，无令牌）
    status, got = _req("GET", f"{shop}/orders/{ref}")
    d = got.get("data") or {}
    got_tracking = (d.get("shipment") or {}).get("tracking_no")
    ok6 = (status == 200 and got_tracking == TRACKING
           and d.get("fulfillment_state") == "shipped")
    steps.append({"step": "6-buyer-read", "ok": ok6, "status": status,
                  "tracking_no": got_tracking,
                  **({} if ok6 else {"reason": got.get("error") or d})})

    return {"ok": all(s["ok"] for s in steps), "order_ref": ref, "steps": steps}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="零售闭环链探针")
    ap.add_argument("--base", required=True)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--merchant-token", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not args.merchant_token:
        print("3 跳过：缺 --merchant-token")
        return 3
    result = probe(args.base, args.tenant, args.merchant_token)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(f"{'零售全环通' if result['ok'] else '零售闭环未通'} —— {args.tenant}")
        for s in result["steps"]:
            print(f"  {'ok' if s['ok'] else 'x '} {s['step']}",
                  json.dumps({k: v for k, v in s.items() if k not in ("step", "ok")},
                             ensure_ascii=False))
    if result.get("skip"):
        return 3
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
