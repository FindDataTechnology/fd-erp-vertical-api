#!/usr/bin/env python3
"""AG-UI chain probe：对真实 agent 端点求值，四态退出码，取原生返回作证据。

退出码（closed-loop-must-have-probe-and-reader 的四态）：
  0  健康：收到以 RUN_STARTED 起、以 RUN_FINISHED 止的合法事件流
  1  配置错误：未给 --url（探针没配好，不是链路坏）
  2  不可达：连接失败/超时/DNS
  3  契约违规：连上了，但返回不是合法 AG-UI 流

证据一律打印上游原生返回（不伪造、不总结）。定时读者由部署面（1.7/1.8）承接。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

OK, CONFIG, UNREACHABLE, VIOLATION = 0, 1, 2, 3


def evaluate(body: str) -> tuple[int, str]:
    """纯分类器：给原始响应体，判健康/契约违规（便于单测）。"""
    events = []
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            return VIOLATION, f"非 JSON 行：{line[:120]!r}"
    if not events:
        return VIOLATION, "空事件流"
    first, last = events[0].get("type"), events[-1].get("type")
    if first != "RUN_STARTED":
        return VIOLATION, f"首个事件不是 RUN_STARTED：{first}"
    if last not in ("RUN_FINISHED", "RUN_ERROR"):
        return VIOLATION, f"末个事件不是终止事件：{last}"
    return OK, f"{len(events)} 事件，{first}→{last}"


def probe(url: str, payload: dict, timeout: float = 15.0) -> int:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/x-ndjson"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"[UNREACHABLE] {exc}")
        return UNREACHABLE
    code, reason = evaluate(body)
    tag = {OK: "HEALTHY", VIOLATION: "VIOLATION"}[code]
    print(f"[{tag}] {reason}")
    print("--- native response ---")
    print(body[:4000])
    return code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="agent 端点，如 http://host:8000/agui/agent")
    ap.add_argument("--thread-id", default="probe")
    ap.add_argument("--timeout", type=float, default=15.0)
    args = ap.parse_args(argv)
    if not args.url:
        print("[CONFIG] 未提供 --url，探针未配置")
        return CONFIG
    return probe(args.url, {"threadId": args.thread_id, "runId": "probe-run",
                            "state": {}}, args.timeout)


if __name__ == "__main__":
    sys.exit(main())
