"""AG-UI 协议试点：交易协商面的人审回路（change: agent-interaction-loop A）。

**为什么是独立 app**：fd-erp-vertical-api 本身是 REST 面，没有可复用的「agent run
loop」；把一条新公开路由塞进它的租户闸/契约审计（SHOP_PATHS + check_rest_surface）
风险大、收益小。故本模块是一个**独立 FastAPI app**，把交易链的敏感动作
`drivers.trade.accept_quote` 包成一次 AG-UI run，试点完可整体删除、零回滚成本。

**协议形态**（AG-UI 1.0 子集，camelCase 线格式）：
  - 首次 run：RUN_STARTED → STATE_SNAPSHOT → RUN_FINISHED{outcome:interrupt}
    （**不产生任何副作用**；敏感动作挂在 interrupt 后面）
  - 人批准后的新 run（带 resume）：RUN_STARTED → TOOL_CALL_START/ARGS →
    accept_quote → TOOL_CALL_END/RESULT → STATE_DELTA → RUN_FINISHED{success}
  - 人拒绝的 resume：RUN_FINISHED{success}，**不调用 accept_quote**

**边界**：本模块不 import 任何 DB/内核；只经注入的 `TradeBackend` 触及交易面
（生产注入 HTTP 客户端，测试注入 fake）。不写内核表、不落账。
"""
from __future__ import annotations

import json
import time as _time
import uuid
from typing import Any, Callable, Protocol

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

PROTOCOL_VERSION = "1.0"
INLINE_TEXT_LIMIT = 280  # shortcut: 事件整体一次性返回（非真流式），够试点用；要真流式再换 StreamingResponse
RESOLVED_TTL = 3600  # 幂等去重窗口（秒）


class TradeBackend(Protocol):
    """交易面在 agent 侧的窄接口。生产形态是 HTTP 客户端，测试是 fake。"""

    def accept_quote(self, *, quote_ref: str, qty: Any, ship_to: dict,
                     channel: str, buyer_ref: str) -> dict: ...


# --------------------------------------------------------------------------- #
# 事件构造器（AG-UI 1.0 名称 + camelCase 字段）
# --------------------------------------------------------------------------- #

def run_started(thread_id: str, run_id: str) -> dict:
    return {"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id,
            "protocolVersion": PROTOCOL_VERSION}


def run_finished(thread_id: str, run_id: str, outcome: dict) -> dict:
    return {"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id,
            "outcome": outcome}


def run_error(thread_id: str, run_id: str, message: str) -> dict:
    return {"type": "RUN_ERROR", "threadId": thread_id, "runId": run_id,
            "message": message}


def text_message(message_id: str, text: str) -> list[dict]:
    return [
        {"type": "TEXT_MESSAGE_START", "messageId": message_id, "role": "assistant"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": message_id, "delta": text},
        {"type": "TEXT_MESSAGE_END", "messageId": message_id},
    ]


def tool_call(call_id: str, name: str, args: dict, result: Any = None) -> list[dict]:
    events = [
        {"type": "TOOL_CALL_START", "toolCallId": call_id, "toolCallName": name},
        {"type": "TOOL_CALL_ARGS", "toolCallId": call_id,
         "delta": json.dumps(args, ensure_ascii=False)},
    ]
    if result is not None:
        events.append({"type": "TOOL_CALL_END", "toolCallId": call_id})
        events.append({"type": "TOOL_CALL_RESULT", "messageId": call_id + "-res",
                       "toolCallId": call_id, "role": "tool",
                       "content": json.dumps(result, ensure_ascii=False)})
    return events


def state_snapshot(snapshot: dict) -> dict:
    return {"type": "STATE_SNAPSHOT", "snapshot": snapshot}


def state_delta(ops: list[dict]) -> dict:
    return {"type": "STATE_DELTA", "delta": ops}


# --------------------------------------------------------------------------- #
# run loop
# --------------------------------------------------------------------------- #

def interrupt_id_for(thread_id: str) -> str:
    return f"approve-accept-quote-{thread_id}"


class AguiTradeAgent:
    """把「接受报价 = 下单」这条敏感动作包成一次需人审的 AG-UI run。"""

    def __init__(self, backend: TradeBackend):
        self.backend = backend
        # 幂等去重：已处理过的 interrupt → 时间戳（防重复 resume 重复下单）。
        # shortcut: 仅单进程内存态（重启/多副本不共享）；正式化换成持久去重表。
        self._resolved: dict[str, float] = {}

    def _replayed(self, iid: str) -> bool:
        ts = self._resolved.get(iid)
        if ts is None:
            return False
        if _time.time() - ts > RESOLVED_TTL:
            self._resolved.pop(iid, None)
            return False
        return True

    def handle(self, data: dict) -> list[dict]:
        thread_id = str(data.get("threadId") or uuid.uuid4())
        run_id = str(data.get("runId") or uuid.uuid4())
        parent = data.get("parentRunId")
        ctx = dict(data.get("state") or data.get("context") or {})
        events: list[dict] = [run_started(thread_id, run_id)]

        resume = data.get("resume") or []
        if not resume:
            return self._propose(events, thread_id, ctx)

        approved = any(
            (r.get("status") in ("approved", "resolved", "accept")) for r in resume
        )
        if not approved:
            events += text_message(run_id + "-msg", "已拒绝接受报价，未创建订单。")
            events.append(run_finished(thread_id, run_id,
                                       {"type": "success",
                                        "result": {"accepted": False}}))
            return events
        # 批准必须引用本线程开出的那个 interrupt（spec：resume 引用每个待决中断）
        expected = interrupt_id_for(thread_id)
        if expected not in {str(r.get("interruptId")) for r in resume}:
            events.append(run_error(thread_id, run_id,
                                    "resume 未引用本线程的待决 interrupt"))
            return events
        if self._replayed(expected):
            events += text_message(run_id + "-msg", "该批准已处理过，未重复下单。")
            events.append(run_finished(thread_id, run_id,
                                       {"type": "success",
                                        "result": {"accepted": True,
                                                   "replayed": True}}))
            return events
        return self._accept(events, thread_id, run_id, parent, ctx, expected)

    def _propose(self, events, thread_id, ctx):
        ctx = {k: ctx.get(k) for k in
               ("quoteRef", "qty", "shipTo", "channel", "buyerRef") if k in ctx}
        events.append(state_snapshot(ctx))
        events += text_message(
            thread_id + "-msg",
            "已解析报价，准备接受并下单。该动作会创建采购订单，需你批准。")
        events.append(run_finished(thread_id, thread_id, {
            "type": "interrupt",
            "interrupts": [{
                "id": interrupt_id_for(thread_id),
                "action": "accept_quote",
                "reason": "接受报价将创建采购订单（副作用）",
                "payload": ctx,
            }],
        }))
        return events

    def _accept(self, events, thread_id, run_id, parent, ctx, iid):
        quote_ref = str(ctx.get("quoteRef") or "")
        if not quote_ref:
            events.append(run_error(thread_id, run_id, "缺少 quoteRef，无法下单"))
            return events
        args = {"quoteRef": quote_ref, "qty": ctx.get("qty"),
                "shipTo": ctx.get("shipTo") or {},
                "channel": ctx.get("channel"),
                "buyerRef": str(ctx.get("buyerRef") or "agent")}
        call_id = run_id + "-call"
        events.append({"type": "TOOL_CALL_START", "toolCallId": call_id,
                       "toolCallName": "accept_quote"})
        events.append({"type": "TOOL_CALL_ARGS", "toolCallId": call_id,
                       "delta": json.dumps(args, ensure_ascii=False)})
        try:
            result = self.backend.accept_quote(
                quote_ref=quote_ref, qty=ctx.get("qty"),
                ship_to=ctx.get("shipTo") or {},
                channel=str(ctx.get("channel") or ""),
                buyer_ref=str(ctx.get("buyerRef") or "agent"))
        except Exception as exc:  # noqa: BLE001 交易面错误回成 RUN_ERROR，不吞
            events.append({"type": "TOOL_CALL_END", "toolCallId": call_id})
            events.append(run_error(thread_id, run_id, f"accept_quote 失败：{exc}"))
            return events
        events.append({"type": "TOOL_CALL_END", "toolCallId": call_id})
        events.append({"type": "TOOL_CALL_RESULT", "messageId": call_id + "-res",
                       "toolCallId": call_id, "role": "tool",
                       "content": json.dumps(result, ensure_ascii=False)})
        order_ref = result.get("order_ref") or result.get("data", {}).get("order_ref")
        self._resolved[iid] = _time.time()  # 下单成功才登记，失败可重试
        events.append(state_delta([{"op": "add", "path": "/orderRef",
                                    "value": order_ref}]))
        outcome = {"type": "success", "result": result}
        if parent:
            outcome["parentRunId"] = parent
        events.append(run_finished(thread_id, run_id, outcome))
        return events


# --------------------------------------------------------------------------- #
# 编码（SSE 或 NDJSON，按 Accept 头）
# --------------------------------------------------------------------------- #

def encode_chunks(events: list[dict], accept: str = "") -> tuple[str, list[str]]:
    """按事件切块（供流式输出）；encode() 用其 join 得整段。"""
    if "text/event-stream" in (accept or ""):
        return "text/event-stream", [
            f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events]
    return "application/x-ndjson", [
        json.dumps(e, ensure_ascii=False) + "\n" for e in events]


def encode(events: list[dict], accept: str = "") -> tuple[str, str]:
    ct, chunks = encode_chunks(events, accept)
    return ct, "".join(chunks)


# --------------------------------------------------------------------------- #
# AG-UI → 知语房间 overlay 帧（wire-agui-into-zhiyu-room 参考翻译器）
# 房间消费四类：agent_start / agent_thinking / agent_delta / agent_done。
# overlay 是 seq-less、不持久；审批另走持久消息（此处只把气泡开/关/吐字）。
# --------------------------------------------------------------------------- #

def agui_to_room_overlays(events: list[dict], member_id: str,
                          display: str = "Agent") -> list[dict]:
    frames: list[dict] = []
    open_bubble = False
    for e in events:
        t = e.get("type")
        if t == "RUN_STARTED":
            frames.append({"type": "agent_start", "memberId": member_id,
                           "display": display})
            open_bubble = True
        elif t == "TEXT_MESSAGE_CONTENT":
            frames.append({"type": "agent_delta", "memberId": member_id,
                           "delta": e.get("delta", "")})
        elif t == "TOOL_CALL_START":
            frames.append({"type": "agent_delta", "memberId": member_id,
                           "delta": f"\n（调用 {e.get('toolCallName', '工具')}…）\n"})
        elif t == "RUN_FINISHED":
            outcome = e.get("outcome") or {}
            if outcome.get("type") == "interrupt":
                frames.append({"type": "agent_delta", "memberId": member_id,
                               "delta": "\n（等待你审批后继续…）"})
            if open_bubble:
                frames.append({"type": "agent_done", "memberId": member_id})
                open_bubble = False
        elif t == "RUN_ERROR":
            frames.append({"type": "agent_delta", "memberId": member_id,
                           "delta": f"\n[错误] {e.get('message', '')}"})
            if open_bubble:
                frames.append({"type": "agent_done", "memberId": member_id})
                open_bubble = False
    # 不在此处兜底发 agent_done：进行中的 run 被用于「晚到收敛」重建，
    # 提前关气泡会抹掉后续实时 delta。气泡由 RUN_FINISHED/RUN_ERROR 关。
    return frames


def room_overlay_chunks(frames: list[dict]) -> list[str]:
    """房间 SSE 帧：event: overlay + data(JSON)。"""
    return [f"event: overlay\ndata: {json.dumps(f, ensure_ascii=False)}\n\n"
            for f in frames]


def approval_from_events(events: list[dict]) -> dict | None:
    """从 run 事件里抽 interrupt，产出「持久审批」载荷（房间网关据此 memessageAppend）。

    overlay 不持久、不承载审批；这条单独 event: approval，网关落成带 seq 的消息。
    """
    for e in events:
        if e.get("type") != "RUN_FINISHED":
            continue
        outcome = e.get("outcome") or {}
        if outcome.get("type") != "interrupt":
            continue
        ints = outcome.get("interrupts") or []
        if not ints:
            continue
        it = ints[0]
        return {"kind": "approval", "state": "pending",
                "interruptId": it.get("id"), "action": it.get("action"),
                "reason": it.get("reason"), "payload": it.get("payload") or {}}
    return None


# --------------------------------------------------------------------------- #
# 生产 backend：走 HTTP 打 ERP 店面族交易端点（agent 无会话，用 Grant 头）
# --------------------------------------------------------------------------- #

class HttpTradeBackend:
    """把 accept_quote 转发到 ERP 的 `/shop/{tenant}/trade/quotes/{ref}/accept`。

    `opener` 可注入便于测试；生产用 urllib（stdlib，零新依赖）。
    """

    def __init__(self, base_url: str, tenant: str, *, grant_jti: str | None = None,
                 grant_budget: str | None = None, timeout: float = 30.0,
                 opener: Callable | None = None):
        self.base_url = base_url.rstrip("/")
        self.tenant = tenant
        self.grant_jti = grant_jti
        self.grant_budget = grant_budget
        self.timeout = timeout
        self._open = opener or _urllib_open

    def accept_quote(self, *, quote_ref, qty, ship_to, channel, buyer_ref):
        url = f"{self.base_url}/shop/{self.tenant}/trade/quotes/{quote_ref}/accept"
        body = {"qty": qty, "shipTo": ship_to, "channel": channel}
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json",
                   "X-ERP-Trade-Buyer": buyer_ref}
        if self.grant_jti:
            headers["X-ERP-Grant-Jti"] = self.grant_jti
        if self.grant_budget:
            headers["X-ERP-Grant-Budget"] = self.grant_budget
        payload = self._open(url, body, headers, self.timeout)
        return payload.get("data", payload)


def _urllib_open(url: str, body: dict, headers: dict, timeout: float) -> dict:
    from urllib.request import Request, urlopen
    req = Request(url, data=json.dumps(body).encode(), headers=headers,
                  method="POST")
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def backend_from_env() -> "HttpTradeBackend":
    import os
    return HttpTradeBackend(
        base_url=os.environ["ERP_BASE_URL"],
        tenant=os.environ["ERP_TENANT"],
        grant_jti=os.environ.get("ERP_AGUI_GRANT_JTI"),
        grant_budget=os.environ.get("ERP_AGUI_GRANT_BUDGET"),
    )


# --------------------------------------------------------------------------- #
# 独立 app（可整体挂载/删除；不进 ERP 契约审计）
# --------------------------------------------------------------------------- #

def build_agui_app(backend: TradeBackend, token: str | None = None):
    agent = AguiTradeAgent(backend)
    app = FastAPI(title="fd-erp agui pilot")

    @app.get("/health")
    async def health():
        return {"ok": True, "name": "fd-erp-agui",
                "protocolVersion": PROTOCOL_VERSION}

    @app.post("/agui/agent")
    async def run(request: Request):
        # ships-dark：ERP_AGUI_TOKEN 未设 = 不鉴权（与部署现状一致）；设了才强制 Bearer。
        if token and request.headers.get("authorization") != f"Bearer {token}":
            return JSONResponse(status_code=401,
                                content={"error": "unauthorized"})
        try:
            data = await request.json()
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        try:
            events = agent.handle(data)
        except Exception as exc:  # noqa: BLE001
            events = [run_error(str(data.get("threadId") or ""),
                                str(data.get("runId") or ""), str(exc))]
        content_type, chunks = encode_chunks(events, request.headers.get("accept", ""))
        return StreamingResponse(iter(chunks), media_type=content_type)

    @app.post("/agui/room-overlay")
    async def room_overlay(request: Request):
        """参考桥：跑一次 propose，把 AG-UI 事件翻成知语房间 overlay 流。"""
        if token and request.headers.get("authorization") != f"Bearer {token}":
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        try:
            data = await request.json()
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        member_id = str(data.get("memberId") or "agui-agent")
        display = str(data.get("display") or "AG-UI Agent")
        try:
            events = agent.handle({"threadId": data.get("threadId") or uuid.uuid4(),
                                   "runId": data.get("runId") or uuid.uuid4(),
                                   "state": data.get("state") or {}})
        except Exception as exc:  # noqa: BLE001
            events = [run_error("", "", str(exc))]
        frames = agui_to_room_overlays(events, member_id, display)
        chunks = room_overlay_chunks(frames)
        approval = approval_from_events(events)
        if approval:
            chunks.append("event: approval\ndata: "
                          + json.dumps(approval, ensure_ascii=False) + "\n\n")
        return StreamingResponse(iter(chunks), media_type="text/event-stream")

    @app.post("/agui/approve")
    async def approve(request: Request):
        """人审决定 → resume 新 run。供房间网关在 Inbox 批准/拒绝后调用。"""
        if token and request.headers.get("authorization") != f"Bearer {token}":
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        try:
            data = await request.json()
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        thread_id = str(data.get("threadId") or "")
        interrupt_id = str(data.get("interruptId") or interrupt_id_for(thread_id))
        approved = bool(data.get("approved"))
        resume = [{"interruptId": interrupt_id,
                   "status": "approved" if approved else "rejected"}]
        try:
            events = agent.handle({"threadId": thread_id,
                                   "runId": data.get("runId") or uuid.uuid4(),
                                   "parentRunId": data.get("parentRunId"),
                                   "state": data.get("state") or {},
                                   "resume": resume})
        except Exception as exc:  # noqa: BLE001
            events = [run_error(thread_id, "", str(exc))]
        content_type, chunks = encode_chunks(events, request.headers.get("accept", ""))
        return StreamingResponse(iter(chunks), media_type=content_type)

    return app


def play(transport: Callable[[dict], list[dict]], ctx: dict,
         approve: bool = True) -> tuple[list[dict], list[dict]]:
    """最小客户端：驱动一次完整 interrupt → 人决策 → resume 往返。

    返回 (第一轮事件, 第二轮事件)。transport 注入 agent.handle（测试）或 HTTP（生产）。
    """
    thread_id = str(uuid.uuid4())
    first = transport({"threadId": thread_id, "runId": str(uuid.uuid4()),
                       "state": ctx})
    open_interrupts = (first[-1].get("outcome", {}).get("interrupts")
                       if first and first[-1].get("type") == "RUN_FINISHED" else [])
    resume = [{"interruptId": it["id"],
               "status": "approved" if approve else "rejected"}
              for it in open_interrupts]
    second = transport({"threadId": thread_id, "runId": str(uuid.uuid4()),
                        "parentRunId": first[-1].get("runId") if first else None,
                        "state": ctx, "resume": resume})
    return first, second
