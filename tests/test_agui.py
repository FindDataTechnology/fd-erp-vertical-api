"""AG-UI 试点契约测试（change: agent-interaction-loop A）。

纯进程内、不碰 DB/内核/集群：注入 fake backend，断言事件契约、
interrupt/resume 的人审语义，以及「未批准前绝无副作用」的负例。
"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from fd_erp_vertical_api import agui


class FakeBackend:
    def __init__(self):
        self.calls: list[dict] = []

    def accept_quote(self, *, quote_ref, qty, ship_to, channel, buyer_ref):
        self.calls.append(dict(quote_ref=quote_ref, qty=qty, ship_to=ship_to,
                               channel=channel, buyer_ref=buyer_ref))
        return {"order_ref": "SO-AGUI-1", "amount_total": "960.00"}


CTX = {"quoteRef": "Q-1", "qty": 10,
       "shipTo": {"name": "张三", "phone": "13800000000"},
       "channel": "retail-online", "buyerRef": "agent"}


def _agent():
    backend = FakeBackend()
    return agui.AguiTradeAgent(backend), backend


def test_propose_run_interrupts_without_side_effect():
    agent, backend = _agent()
    events = agent.handle({"threadId": "t1", "runId": "r1", "state": CTX})
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert "STATE_SNAPSHOT" in types
    assert "TEXT_MESSAGE_CONTENT" in types
    last = events[-1]
    assert last["type"] == "RUN_FINISHED"
    assert last["outcome"]["type"] == "interrupt"
    assert last["outcome"]["interrupts"][0]["id"] == agui.interrupt_id_for("t1")
    assert backend.calls == []  # 未批准前无任何副作用


def test_approved_resume_calls_accept_exactly_once_with_tool_events():
    agent, backend = _agent()
    first, second = agui.play(agent.handle, CTX, approve=True)
    types = [e["type"] for e in second]
    assert types[0] == "RUN_STARTED"
    assert "TOOL_CALL_START" in types and "TOOL_CALL_RESULT" in types
    assert "STATE_DELTA" in types
    # 顺序：START 先于 RESULT
    assert types.index("TOOL_CALL_START") < types.index("TOOL_CALL_RESULT")
    assert second[-1]["outcome"]["type"] == "success"
    assert len(backend.calls) == 1
    assert backend.calls[0]["quote_ref"] == "Q-1"
    # resume 的 run 链回第一轮
    assert second[-1]["outcome"].get("parentRunId") == first[-1]["runId"]


def test_rejected_resume_never_calls_backend():
    agent, backend = _agent()
    _, second = agui.play(agent.handle, CTX, approve=False)
    types = [e["type"] for e in second]
    assert "TOOL_CALL_START" not in types
    assert backend.calls == []
    assert second[-1]["outcome"] == {"type": "success", "result": {"accepted": False}}


def test_backend_error_becomes_run_error_not_swallowed():
    class Boom:
        def accept_quote(self, **kw):
            raise RuntimeError("MOQ")
    agent = agui.AguiTradeAgent(Boom())
    _, second = agui.play(agent.handle, CTX, approve=True)
    assert second[-1]["type"] == "RUN_ERROR"
    assert "accept_quote 失败" in second[-1]["message"]


def test_resume_without_quote_ref_is_error_no_call():
    agent, backend = _agent()
    ctx = {k: v for k, v in CTX.items() if k != "quoteRef"}
    _, second = agui.play(agent.handle, ctx, approve=True)
    assert second[-1]["type"] == "RUN_ERROR"
    assert backend.calls == []


def test_encode_sse_and_ndjson():
    ev = [agui.run_started("t", "r")]
    ct, body = agui.encode(ev, accept="text/event-stream")
    assert ct == "text/event-stream" and body.startswith("data: ")
    ct2, body2 = agui.encode(ev, accept="")
    assert ct2 == "application/x-ndjson"
    assert json.loads(body2.strip())["type"] == "RUN_STARTED"


def test_route_serves_conforming_stream():
    backend = FakeBackend()
    client = TestClient(agui.build_agui_app(backend))
    r = client.post("/agui/agent", json={"threadId": "t", "runId": "r",
                                         "state": CTX})
    assert r.status_code == 200
    lines = [json.loads(x) for x in r.text.strip().splitlines()]
    assert lines[0]["type"] == "RUN_STARTED"
    assert lines[-1]["outcome"]["type"] == "interrupt"
    assert backend.calls == []


def test_two_clients_one_contract():
    """同一 agent 对两路等价输入产出同一类事件序列（客户端无关）。"""
    agent, _ = _agent()
    a = [e["type"] for e in agent.handle({"threadId": "a", "runId": "ra", "state": CTX})]
    b = [e["type"] for e in agent.handle({"threadId": "b", "runId": "rb", "state": CTX})]
    assert a == b


def test_approved_resume_with_wrong_interrupt_id_is_error_no_call():
    agent, backend = _agent()
    first = agent.handle({"threadId": "tt", "runId": "r1", "state": CTX})
    second = agent.handle({"threadId": "tt", "runId": "r2",
                           "parentRunId": first[-1]["runId"], "state": CTX,
                           "resume": [{"interruptId": "WRONG",
                                       "status": "approved"}]})
    assert second[-1]["type"] == "RUN_ERROR"
    assert backend.calls == []


def test_http_backend_forwards_to_shop_accept_and_unwraps():
    captured = {}

    def opener(url, body, headers, timeout):
        captured.update(url=url, body=body, headers=headers)
        return {"ok": True, "data": {"order_ref": "SO-9"}}

    be = agui.HttpTradeBackend("http://erp:8080/", "acme",
                               grant_jti="j1", grant_budget="50", opener=opener)
    out = be.accept_quote(quote_ref="Q-1", qty=10, ship_to={"n": 1},
                          channel="retail-online", buyer_ref="agent")
    assert out == {"order_ref": "SO-9"}
    assert captured["url"] == "http://erp:8080/shop/acme/trade/quotes/Q-1/accept"
    assert captured["body"] == {"qty": 10, "shipTo": {"n": 1},
                                "channel": "retail-online"}
    assert captured["headers"]["X-ERP-Grant-Jti"] == "j1"
    assert captured["headers"]["X-ERP-Trade-Buyer"] == "agent"


def test_app_with_http_backend_full_approve_roundtrip():
    calls = []

    def opener(url, body, headers, timeout):
        calls.append(body)
        return {"data": {"order_ref": "SO-7"}}

    be = agui.HttpTradeBackend("http://erp", "acme", opener=opener)
    client = TestClient(agui.build_agui_app(be))
    first = [json.loads(x) for x in client.post(
        "/agui/agent", json={"threadId": "t", "runId": "r1", "state": CTX}
    ).text.splitlines() if x.strip()]
    iid = first[-1]["outcome"]["interrupts"][0]["id"]
    second = [json.loads(x) for x in client.post(
        "/agui/agent", json={"threadId": "t", "runId": "r2",
                             "parentRunId": "r1", "state": CTX,
                             "resume": [{"interruptId": iid,
                                         "status": "approved"}]}
    ).text.splitlines() if x.strip()]
    assert second[-1]["outcome"]["type"] == "success"
    assert len(calls) == 1


def test_replayed_approve_does_not_double_order():
    agent, backend = _agent()
    agent.handle({"threadId": "dup", "runId": "r0", "state": CTX})
    iid = agui.interrupt_id_for("dup")
    r1 = agent.handle({"threadId": "dup", "runId": "r1", "state": CTX,
                       "resume": [{"interruptId": iid, "status": "approved"}]})
    assert r1[-1]["outcome"]["type"] == "success" and len(backend.calls) == 1
    # 同一 interrupt 再 resume 一次：不得重复下单
    r2 = agent.handle({"threadId": "dup", "runId": "r2", "state": CTX,
                       "resume": [{"interruptId": iid, "status": "approved"}]})
    assert len(backend.calls) == 1
    assert r2[-1]["outcome"]["result"].get("replayed") is True


def test_health_endpoint():
    client = TestClient(agui.build_agui_app(FakeBackend()))
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_token_guard_when_set():
    client = TestClient(agui.build_agui_app(FakeBackend(), token="s3cr3t"))
    r = client.post("/agui/agent", json={"threadId": "t", "runId": "r", "state": CTX})
    assert r.status_code == 401
    ok = client.post("/agui/agent",
                     json={"threadId": "t", "runId": "r", "state": CTX},
                     headers={"Authorization": "Bearer s3cr3t"})
    assert ok.status_code == 200
    assert client.get("/health").status_code == 200  # 健康探针不受 token 闸


def test_no_token_means_open():
    client = TestClient(agui.build_agui_app(FakeBackend()))
    assert client.post("/agui/agent", json={"threadId": "t", "runId": "r",
                                            "state": CTX}).status_code == 200


def _probe_module():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "scripts" / "agui_probe.py"
    spec = importlib.util.spec_from_file_location("agui_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_probe_classifies_states():
    p = _probe_module()
    good = agui.encode(agui.AguiTradeAgent(FakeBackend()).handle(
        {"threadId": "t", "runId": "r", "state": {}}), "")[1]
    assert p.evaluate(good)[0] == p.OK
    assert p.evaluate("")[0] == p.VIOLATION
    assert p.evaluate('{"type":"ROGUE"}')[0] == p.VIOLATION
    assert p.main(["--url", ""]) in (p.CONFIG,) or p.main([]) == p.CONFIG

