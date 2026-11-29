"""AG-UI → 知语房间 overlay 翻译 + 端点（wire-agui-into-zhiyu-room 1.x）。"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from fd_erp_vertical_api import agui


class FakeBackend:
    def accept_quote(self, **kw):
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
    ts = [d["type"] for d in datas]
    assert ts[0] == "agent_start" and ts[-1] == "agent_done"
    assert all(d["memberId"] == "seat1" for d in datas)
