"""SE 售后处置 API（change: add-erp-aftersale-disposition 4.x/7.x）。

判据：
  1. 运营侧队列/详情只覆盖本人名下客户，越域与不存在同码 404；
  2. 状态机按 submitted→accepted→processing→completed/rejected 推进；
  3. 完成态必须绑定已确认的入库单（退货），未确认被拒；
  4. 缺 `aftersale.disposition.write` 时写被拒、读可用（读不覆盖写）；
  5. 客户侧详情回显真实节点与驳回原因。
"""
from __future__ import annotations

import json

from .conftest import TENANT, _h, _h_se

UE = "/erp/supply-chain/v1/ue"
SE = "/erp/supply-chain/v1/se"


def _confirmed_order(client, customer_id: str) -> str:
    r = client.post(f"{UE}/orders", headers=_h(customer_id),
                    json={"lines": [{"productId": "SKU-001", "qty": 4,
                                     "unit": "个"}],
                          "shipping": {"receiver": "张三", "phone": "138****0000",
                                       "address": "杭州市××路 1 号"}})
    assert r.status_code == 200, r.text
    order_ref = r.json()["data"]["order_ref"]
    d = client.app.state.drivers
    rec = [e for e in d.orders._events()
           if e.get("record") == "order" and e.get("ref") == order_ref]
    d.orders.confirm_order(rec[0]["request_id"], decided_by="owner")
    return order_ref


def _aftersale(client, customer_id: str, order_ref: str) -> str:
    r = client.post(f"{UE}/aftersale-requests", headers=_h(customer_id),
                    json={"orderId": order_ref,
                          "lines": [{"product": "SKU-001", "qty": 2, "unit": "个"}],
                          "kind": "return"})
    assert r.status_code == 200, r.text
    return r.json()["data"]["requestId"]


def _confirmed_receipt(client, ref: str = "IR-T1") -> str:
    d = client.app.state.drivers
    d.inventory.receive(warehouse="WH1", ref=ref,
                        lines=[{"sku": "SKU-001", "qty": "2", "unit": "个",
                                "lot": "L1"}])
    for ln in d.inventory.document(ref)["lines"]:
        client.app.state.kernel.decide_event(ln["stable_id"], "accepted",
                                             note="test gate")
    d.inventory.project(ref)
    return ref


def test_aftersale_disposition_full_chain(client_faces, seeded_faces):
    client = client_faces
    cust1 = seeded_faces["cust1"]
    ref = _aftersale(client, cust1, _confirmed_order(client, cust1))

    # 队列（只列名下客户）
    r = client.get(f"{SE}/aftersale-requests?status=submitted", headers=_h_se())
    assert r.status_code == 200, r.text
    rows = r.json()["rows"]
    assert [x["requestId"] for x in rows] == [ref]

    # 接单 → 处置中
    assert client.post(f"{SE}/aftersale-requests/{ref}/accept",
                       headers=_h_se(), json={}).status_code == 200
    assert client.post(f"{SE}/aftersale-requests/{ref}/processing",
                       headers=_h_se(), json={}).status_code == 200

    # 未确认的入库单不能完成
    d = client.app.state.drivers
    d.inventory.receive(warehouse="WH1", ref="IR-PENDING",
                        lines=[{"sku": "SKU-001", "qty": "2", "unit": "个",
                                "lot": "L1"}])
    r = client.post(f"{SE}/aftersale-requests/{ref}/complete", headers=_h_se(),
                    json={"inventoryRef": "IR-PENDING"})
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "WORKFLOW_STATE"

    # 确认后完成
    receipt = _confirmed_receipt(client)
    r = client.post(f"{SE}/aftersale-requests/{ref}/complete", headers=_h_se(),
                    json={"inventoryRef": receipt})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "completed"

    # 客户侧详情：真实节点、终态
    r = client.get(f"{UE}/aftersale-requests/{ref}", headers=_h(cust1))
    assert r.status_code == 200, r.text
    detail = r.json()["data"]
    assert [x["status"] for x in detail["timeline"]] == [
        "submitted", "accepted", "processing", "completed"]
    assert detail["settlement_ref"] == receipt


def test_reject_requires_reason_and_is_visible(client_faces, seeded_faces):
    client = client_faces
    cust1 = seeded_faces["cust1"]
    ref = _aftersale(client, cust1, _confirmed_order(client, cust1))

    r = client.post(f"{SE}/aftersale-requests/{ref}/reject", headers=_h_se(),
                    json={"reason": "  "})
    assert r.status_code == 400, r.text
    r = client.post(f"{SE}/aftersale-requests/{ref}/reject", headers=_h_se(),
                    json={"reason": "凭证不足"})
    assert r.status_code == 200, r.text
    r = client.get(f"{UE}/aftersale-requests/{ref}", headers=_h(cust1))
    detail = r.json()["data"]
    assert detail["status"] == "rejected"
    assert detail["reject_reason"] == "凭证不足"
    assert "驳回" in detail["next_action"]


def test_cross_staff_request_is_404(client_faces, seeded_faces):
    client = client_faces
    cust2 = seeded_faces["cust2"]  # sales_rep=S-002
    ref = _aftersale(client, cust2, _confirmed_order(client, cust2))
    r = client.get(f"{SE}/aftersale-requests/{ref}", headers=_h_se("S-001"))
    assert r.status_code == 404
    # 不存在与越域同码
    r2 = client.get(f"{SE}/aftersale-requests/AS-NOPE", headers=_h_se("S-001"))
    assert r2.status_code == 404
    assert r.json()["error"]["code"] == r2.json()["error"]["code"]


def test_read_grant_does_not_cover_write(client_faces, seeded_faces,
                                         reset_db, tmp_path, dsn):
    # 用只读授权建一个客户端：读成功、写 403
    from .conftest import FULL_GRANTS_4, _make_app

    auth = {k: list(v) for k, v in FULL_GRANTS_4.items()}
    auth["supply-chain.se"] = [g for g in auth["supply-chain.se"]
                               if g != "aftersale.disposition.write"]
    client = _make_app(tmp_path, dsn, pageset_json=json.dumps(auth))
    cust1 = seeded_faces["cust1"]
    # 用主客户端建单据，再用只读客户端处置
    ref = _aftersale(client_faces, cust1, _confirmed_order(client_faces, cust1))
    assert client.get(f"{SE}/aftersale-requests/{ref}",
                      headers=_h_se()).status_code == 200
    assert client.post(f"{SE}/aftersale-requests/{ref}/accept",
                       headers=_h_se(), json={}).status_code == 403
