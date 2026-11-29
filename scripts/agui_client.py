#!/usr/bin/env python3
"""最小 AG-UI 客户端：propose → 读 interrupt → 人决策 → resume。

用法：
  scripts/agui_client.py --url http://host:8000/agui/agent \
      --quote-ref Q-1 --qty 10 --channel retail-online --approve
  去掉 --approve 即拒绝（不产生订单）。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
import uuid


def http_transport(url: str):
    def send(payload: dict) -> list[dict]:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Accept": "application/x-ndjson"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode()
        return [json.loads(x) for x in body.splitlines() if x.strip()]
    return send


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--quote-ref", required=True)
    ap.add_argument("--qty", type=int, required=True)
    ap.add_argument("--channel", required=True)
    ap.add_argument("--approve", action="store_true")
    args = ap.parse_args(argv)

    ctx = {"quoteRef": args.quote_ref, "qty": args.qty, "channel": args.channel,
           "shipTo": {"name": "张三", "phone": "13800000000"}}
    send = http_transport(args.url)
    thread_id = str(uuid.uuid4())

    first = send({"threadId": thread_id, "runId": str(uuid.uuid4()),
                  "state": ctx})
    last = first[-1]
    interrupts = last.get("outcome", {}).get("interrupts", [])
    print(f"propose run → {last.get('outcome', {}).get('type')}；"
          f"{len(interrupts)} 个待决")
    for it in interrupts:
        print(f"  待批：{it.get('reason')} / payload={it.get('payload')}")

    resume = [{"interruptId": it["id"],
               "status": "approved" if args.approve else "rejected"}
              for it in interrupts]
    second = send({"threadId": thread_id, "runId": str(uuid.uuid4()),
                   "parentRunId": last.get("runId"), "state": ctx,
                   "resume": resume})
    for e in second:
        print(f"  {e.get('type')}")
    print("结果：", second[-1].get("outcome"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
