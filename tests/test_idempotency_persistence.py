"""下单幂等的持久化（change fix-storefront-transaction-consistency §2）。

判据：同键下单单据落盘；清进程内表（模拟重启）后重新 bind，仍能回放首单、
不新建。旧实现是纯进程内 dict，重启即忘 → 同键会再下一单。

这里直接测模块级持久化助手（`_bind_idempotency` / `_remember_idempotency`），
不经 HTTP、不碰 Postgres。
"""
from __future__ import annotations

import json

import pytest

import fd_erp_vertical_api.storefront as sf


@pytest.fixture()
def bound(tmp_path):
    sf._ORDER_IDEMPOTENCY.clear()
    sf._bind_idempotency("t-idem", str(tmp_path))
    yield tmp_path
    sf._ORDER_IDEMPOTENCY.clear()


def test_remember_writes_to_disk(bound):
    sf._remember_idempotency("k1", {"order_ref": "SO-AAA", "amount_total": "9"})
    path = bound / "order-idempotency-t-idem.json"
    assert path.exists(), "幂等键没落盘"
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["entries"]["k1"]["order_ref"] == "SO-AAA"


def test_rebind_after_memory_loss_still_replays(bound):
    """模拟重启：清内存后再 bind，同键仍在。"""
    sf._remember_idempotency("k1", {"order_ref": "SO-AAA"})
    sf._ORDER_IDEMPOTENCY.clear()          # 进程重启，内存表清空
    sf._IDEMPOTENCY_BOUND = None
    sf._bind_idempotency("t-idem", str(bound))
    assert sf._ORDER_IDEMPOTENCY.get("k1") == {"order_ref": "SO-AAA"}


def test_old_pure_dict_would_forget(bound):
    """反证：只写进程内 dict（旧行为）经一次内存清空就丢了。"""
    sf._ORDER_IDEMPOTENCY["k2"] = {"order_ref": "SO-BBB"}
    sf._ORDER_IDEMPOTENCY.clear()
    sf._IDEMPOTENCY_BOUND = None
    sf._bind_idempotency("t-idem", str(bound))
    assert "k2" not in sf._ORDER_IDEMPOTENCY, "未落盘的键重启后本应丢失（证明持久化必要）"
