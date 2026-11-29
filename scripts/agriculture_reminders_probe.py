#!/usr/bin/env python3
# 正本：fd-erp/tools/agriculture_reminders_probe.py。本文件是**随镜像出片的副本**——链探针的定时读者在集群内跑它。改行为先改正本，再同步本副本（保留本行出处）。
"""农业溯源提醒链探针（change: add-agriculture-traceability-vertical 5.2）。

按 `constraints/closed-loop-must-have-probe-and-reader`：宣称「提醒可用」必须有链探针
+ 集群内定时读者。本探针只读：取提醒清单，校验响应形状，不写任何记录。

四态退出码：
  0  提醒面可用（200 + data 为数组；0 条也合法）
  1  链路断（非 200，或响应形状不符——打印上游原始返回）
  2  未配置（缺 --api/--tenant/--staff）
  3  上游不可达（连接失败/超时）

用法：
  python3 agriculture_reminders_probe.py --api http://fd-erp-vertical-api \
      --tenant acme --staff ops [--days 3] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

OK, BROKEN, UNCONFIGURED, UNREACHABLE = 0, 1, 2, 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="")
    ap.add_argument("--tenant", default="")
    ap.add_argument("--staff", default="")
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.api or not a.tenant or not a.staff:
        print("UNCONFIGURED: --api/--tenant/--staff 必填", file=sys.stderr)
        return UNCONFIGURED

    url = (a.api.rstrip("/")
           + f"/erp/agriculture/v1/reminders?days={int(a.days)}")
    req = urllib.request.Request(url, headers={
        "X-ERP-Tenant": a.tenant, "X-ERP-Staff": a.staff,
        "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        print(f"BROKEN: HTTP {exc.code} :: {exc.read()[:400].decode(errors='replace')}")
        return BROKEN
    except Exception as exc:  # noqa: BLE001 — 网络层一律归为不可达
        print(f"UNREACHABLE: {type(exc).__name__}: {exc}")
        return UNREACHABLE

    try:
        body = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        print(f"BROKEN: 非 JSON 响应 :: {raw[:200].decode(errors='replace')}")
        return BROKEN
    rows = body.get("data")
    if status != 200 or not isinstance(rows, list):
        print(f"BROKEN: HTTP {status}，响应无 data 数组 :: "
              f"{json.dumps(body, ensure_ascii=False)[:400]}")
        return BROKEN

    summary = {
        "total": len(rows),
        "imminent": sum(1 for r in rows if r.get("status") == "imminent"),
        "blocked": sum(1 for r in rows if r.get("status") == "blocked"),
        "earliest_safe_after": min(
            (str(r.get("safe_after")) for r in rows if r.get("safe_after")),
            default=None),
    }
    print(json.dumps(summary, ensure_ascii=False) if a.json else
          "OK: " + json.dumps(summary, ensure_ascii=False))
    return OK


if __name__ == "__main__":
    sys.exit(main())
