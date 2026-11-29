"""AG-UI → 知语房间 overlay 翻译 + 端点（wire-agui-into-zhiyu-room 1.x）。"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from fd_erp_vertical_api import agui


class FakeBackend:
    def __init__(self):
        self.calls = []

    def accept_quote(self, **kw):
        self.calls.append(kw)
        return {"order_ref": "SO-ROOM-1", "amount_total": "960"}


CTX = {"quoteRef": "Q-1", "qty": 10, "channel": "retail-online",
       "shipTo": {"name": "张", "phone": "1"}}


def _types(frames):
    return [f["type"] for f in frames]


def test_propose_maps_to_start_delta_done():
    agent = agui.AguiTradeAgent(FakeBackend())
    events = agent.handle({"threadId": "t", "runId": "r", "state": CTX})
    frames = agui.agui_to_room_overlays(events, "seat1", "交易员")
    ts = _types(frames)
    assert ts[0] == "agent_start"
    assert frames[0]["memberId"] == "seat1" and frames[0]["display"] == "交易员"
    assert "agent_delta" in ts
    # interrupt 落成可读 delta，且气泡被 RUN_FINISHED 关掉
    assert any("审批" in f.get("delta", "") for f in frames if f["type"] == "agent_delta")
    assert ts[-1] == "agent_done"


def test_approve_folds_tool_call_into_delta():
    agent = agui.AguiTradeAgent(FakeBackend())
    first = agent.handle({"threadId": "t", "runId": "r0", "state": CTX})
    iid = first[-1]["outcome"]["interrupts"][0]["id"]
    second = agent.handle({"threadId": "t", "runId": "r2", "parentRunId": "r0",
                           "state": CTX,
                           "resume": [{"interruptId": iid, "status": "approved"}]})
    frames = agui.agui_to_room_overlays(second, "seat1")
    assert any("accept_quote" in f.get("delta", "") for f in frames
               if f["type"] == "agent_delta")
    assert _types(frames)[-1] == "agent_done"


def test_late_join_rebuild_has_no_premature_done():
    # 进行中的 run：只有 STARTED + 已到的 delta，没有 RUN_FINISHED
    partial = [
        agui.run_started("t", "r"),
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "已解析"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "报价"},
    ]
    frames = agui.agui_to_room_overlays(partial, "seat1")
    assert frames[0]["type"] == "agent_start"
    assert all(f["type"] != "agent_done" for f in frames)
    joined = "".join(f["delta"] for f in frames if f["type"] == "agent_delta")
    assert joined == "已解析报价"


def test_room_overlay_endpoint_streams_overlay_frames():
    client = TestClient(agui.build_agui_app(FakeBackend()))
    r = client.post("/agui/room-overlay",
                    json={"threadId": "t", "runId": "r", "memberId": "seat1",
                          "state": CTX})
    assert r.status_code == 200
    assert "event: overlay" in r.text
    datas = [json.loads(line[5:]) for line in r.text.splitlines()
             if line.startswith("data:")]
    ts = [d["type"] for d in datas if "type" in d]
    assert ts[0] == "agent_start" and ts[-1] == "agent_done"
    assert all(d.get("memberId") == "seat1" for d in datas if "type" in d)


def test_approval_from_interrupt():
    agent = agui.AguiTradeAgent(FakeBackend())
    events = agent.handle({"threadId": "t", "runId": "r", "state": CTX})
    appr = agui.approval_from_events(events)
    assert appr and appr["kind"] == "approval" and appr["state"] == "pending"
    assert appr["interruptId"] == agui.interrupt_id_for("t")
    assert appr["action"] == "accept_quote"


def test_room_overlay_emits_approval_event_separate_from_overlay():
    client = TestClient(agui.build_agui_app(FakeBackend()))
    r = client.post("/agui/room-overlay",
                    json={"threadId": "t", "runId": "r", "memberId": "seat1",
                          "state": CTX})
    # 审批走独立的 event: approval，不与 overlay 混在一起
    assert "event: approval" in r.text
    appr_line = [l for l in r.text.splitlines() if l.startswith("event: approval")]
    assert len(appr_line) == 1
    blob = r.text.split("event: approval", 1)[1]
    payload = json.loads(blob.split("data: ", 1)[1].split("\n\n", 1)[0])
    assert payload["state"] == "pending" and payload["interruptId"]



def _datas(resp):
    out = []
    for line in resp.text.splitlines():
        s = line.strip()
        if s.startswith("data:"):
            s = s[5:].strip()
        if not s:
            continue
        try:
            out.append(json.loads(s))
        except json.JSONDecodeError:
            continue
    return out


def test_approve_endpoint_resumes_and_orders_once():
    backend = FakeBackend()
    client = TestClient(agui.build_agui_app(backend))
    client.post("/agui/agent", json={"threadId": "t", "runId": "r", "state": CTX})
    r = client.post("/agui/approve", json={"threadId": "t", "approved": True, "state": CTX})
    assert r.status_code == 200
    assert _datas(r)[-1]["outcome"]["type"] == "success"
    assert len(backend.calls) == 1


def test_approve_reject_makes_no_order():
    backend = FakeBackend()
    client = TestClient(agui.build_agui_app(backend))
    client.post("/agui/agent", json={"threadId": "t2", "runId": "r", "state": CTX})
    r = client.post("/agui/approve", json={"threadId": "t2", "approved": False, "state": CTX})
    assert _datas(r)[-1]["outcome"]["result"] == {"accepted": False}
    assert backend.calls == []


def test_approve_replay_no_double_order():
    backend = FakeBackend()
    client = TestClient(agui.build_agui_app(backend))
    client.post("/agui/agent", json={"threadId": "t3", "runId": "r", "state": CTX})
    client.post("/agui/approve", json={"threadId": "t3", "approved": True, "state": CTX})
    r2 = client.post("/agui/approve", json={"threadId": "t3", "approved": True, "state": CTX})
    assert _datas(r2)[-1]["outcome"]["result"].get("replayed") is True
    assert len(backend.calls) == 1
