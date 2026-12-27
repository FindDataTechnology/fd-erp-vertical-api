"""ERP / 电商领域 solution-ops/v1 匿名只读投影。

只读租户数据目录（``ERP_API_DATA_DIR``）里的 JSONL 台账与配置开关：
不调用内核、不改数据、不输出客户/商品正文、内部地址或凭据。供 FACET
领域解决方案页经匿名上游消费。
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))
FRESH_DAYS = 14


def _now() -> datetime:
    return datetime.now(CST)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CST).isoformat(timespec="seconds")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def _read_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        with path.open(encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _file_age_days(path: Path, now: datetime) -> float | None:
    if not path.exists():
        return None
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None
    return round((now - mtime).total_seconds() / 86400, 1)


def _status_from_checks(checks: list[dict[str, Any]]) -> str:
    statuses = [str(c.get("status") or "unknown") for c in checks]
    if "fail" in statuses:
        return "fail"
    if any(s in ("warn", "blocked", "unknown") for s in statuses):
        return "warn"
    return "pass" if statuses and all(s == "pass" for s in statuses) else "unknown"


def _check(cid: str, label: str, ok: bool, detail: str, *, status: str | None = None) -> dict[str, Any]:
    return {
        "id": cid,
        "label": label,
        "ok": bool(ok),
        "status": status or ("pass" if ok else "fail"),
        "detail": detail,
    }


def _collect_facts(data_dir: Path, tenant_id: str) -> dict[str, Any]:
    if not data_dir.is_dir():
        raise FileNotFoundError(f"data dir missing: {data_dir}")
    suffix = f"-{tenant_id}.jsonl"
    master_rows = _read_jsonl(data_dir / f"masterdata{suffix}")
    orch_rows = _read_jsonl(data_dir / f"orchestration{suffix}")
    inventory_rows = _read_jsonl(data_dir / f"inventory{suffix}")
    fulfillment_rows = _read_jsonl(data_dir / f"fulfillment{suffix}")
    shop_event_rows = _read_jsonl(data_dir / f"shop-events{suffix}")

    entities: dict[str, dict[str, Any]] = {}
    for row in master_rows:
        eid = row.get("entity_id") or row.get("id")
        if not eid:
            continue
        entities[str(eid)] = {
            "kind": str(row.get("kind") or "unknown"),
            "event": str(row.get("event") or ""),
            "status": str(row.get("status") or ""),
        }
    entity_kinds = Counter(v["kind"] for v in entities.values())
    active_entities = sum(
        1
        for v in entities.values()
        if v["event"] not in ("delete", "deleted", "archive", "archived")
        and v["status"] not in ("deleted", "archived", "inactive")
    )

    latest_records: dict[tuple[str, str], tuple[str, str]] = {}
    for row in orch_rows:
        rec = str(row.get("record") or "unknown")
        ref = str(row.get("ref") or row.get("request_id") or "")
        if not ref:
            continue
        latest_records[(rec, ref)] = (str(row.get("event") or ""), str(row.get("status") or ""))
    record_counts = Counter(k[0] for k in latest_records)
    order_states = Counter(v for k, v in latest_records.items() if k[0] == "order")
    order_events = Counter(v[0] for k, v in latest_records.items() if k[0] == "order")
    orders_total = sum(order_states.values())
    orders_cancelled = sum(
        n for (ev, st), n in order_states.items() if st == "cancelled" or ev == "cancelled"
    )
    orders_confirmed = sum(
        n for (ev, st), n in order_states.items() if st == "confirmed" and ev != "cancelled"
    )

    stock = _read_json(data_dir / f"stock-{tenant_id}.json")
    stock_items = len(stock) if isinstance(stock, (dict, list)) else 0

    files = {
        "masterdata": data_dir / f"masterdata{suffix}",
        "orchestration": data_dir / f"orchestration{suffix}",
        "inventory": data_dir / f"inventory{suffix}",
        "fulfillment": data_dir / f"fulfillment{suffix}",
        "shop_events": data_dir / f"shop-events{suffix}",
    }
    return {
        "entities": len(entities),
        "active_entities": active_entities,
        "entity_kinds": dict(entity_kinds),
        "master_rows": len(master_rows),
        "order_records": record_counts.get("order", 0),
        "orders_total": orders_total,
        "orders_cancelled": orders_cancelled,
        "orders_confirmed": orders_confirmed,
        "record_counts": dict(record_counts),
        "inventory_rows": len(inventory_rows),
        "fulfillment_rows": len(fulfillment_rows),
        "shop_event_rows": len(shop_event_rows),
        "shop_events": Counter(str(r.get("type") or r.get("event") or "unknown") for r in shop_event_rows),
        "stock_items": stock_items,
        "file_age_days": {k: _file_age_days(p, _now()) for k, p in files.items()},
    }


def _envelope(
    *,
    domain: str,
    title: str,
    source: str,
    checks: list[dict[str, Any]],
    signals: list[dict[str, Any]],
    metrics: list[dict[str, Any]],
    honesty: list[str],
    generated_at: datetime,
) -> dict[str, Any]:
    eval_status = _status_from_checks(checks)
    counts = {"pass": 0, "warn": 0, "fail": 0, "unknown": 0}
    for c in checks:
        st = str(c.get("status") or "unknown")
        counts[st if st in counts else "unknown"] += 1
    passed = counts["pass"]
    mon_status = "fail" if any(not s.get("ok") for s in signals) else ("pass" if signals else "unknown")
    return {
        "schema": "solution-ops/v1",
        "domain": domain,
        "solution": domain,
        "title": title,
        "generated_at": _iso(generated_at),
        "available": True,
        "evaluation": {
            "available": True,
            "status": eval_status,
            "source": source,
            "summary": f"{passed}/{len(checks)} 项检查通过（{counts['warn']} warn / {counts['fail']} fail）",
            "counts": counts,
            "checks": checks,
        },
        "monitoring": {
            "available": True,
            "status": mon_status,
            "source": source,
            "generated_at": _iso(generated_at),
            "signals": signals,
        },
        "metrics": metrics,
        "honesty": honesty,
    }


def _kind_summary(kinds: dict[str, int]) -> str:
    parts = [f"{k} {v}" for k, v in sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0]))]
    return " / ".join(parts) if parts else "无"


def collect_erp_ops(settings: Any) -> dict[str, Any]:
    now = _now()
    facts = _collect_facts(Path(settings.data_path()), settings.tenant_id)
    products = int(facts["entity_kinds"].get("product", 0))
    retail_ok = bool(getattr(settings, "retail_channel", None)) and products > 0
    cancel_ratio = facts["orders_cancelled"] / facts["orders_total"] if facts["orders_total"] else 0.0
    checks = [
        _check(
            "master_data",
            "主数据实体已入账",
            facts["entities"] > 0,
            f"{facts['entities']} 个实体（{_kind_summary(facts['entity_kinds'])}）",
        ),
        _check(
            "order_pipeline",
            "订单编排有真实订单",
            facts["orders_total"] >= 1 and facts["orders_confirmed"] >= 1,
            f"{facts['orders_total']} 笔订单（confirmed {facts['orders_confirmed']} / cancelled {facts['orders_cancelled']}）",
        ),
        _check(
            "fulfillment_records",
            "履约交接与履约事件已入账",
            facts["record_counts"].get("fulfillment_handoff", 0) > 0 or facts["fulfillment_rows"] > 0,
            f"{facts['record_counts'].get('fulfillment_handoff', 0)} 个履约交接记录、{facts['fulfillment_rows']} 条履约事件",
        ),
        _check(
            "retail_channel_configured",
            "零售渠道与店面商品已配置",
            retail_ok,
            f"渠道 {'已配置' if getattr(settings, 'retail_channel', None) else '未配置'}；商品 {products} 个",
        ),
    ]
    signals = [
        {
            "id": "order_cancelled_ratio",
            "label": "订单取消占比",
            "ok": facts["orders_total"] == 0 or cancel_ratio <= 0.5,
            "detail": f"{facts['orders_cancelled']}/{facts['orders_total']} ({round(cancel_ratio * 100, 1)}%)",
        },
        {
            "id": "inventory_events",
            "label": "库存作业事件",
            "ok": facts["inventory_rows"] > 0,
            "detail": f"{facts['inventory_rows']} 条库存事件",
        },
        {
            "id": "master_data_freshness",
            "label": "主数据文件新鲜度",
            "ok": (facts["file_age_days"].get("masterdata") is not None and facts["file_age_days"]["masterdata"] <= 60),
            "detail": (
                f"{facts['file_age_days']['masterdata']} 天前更新"
                if facts["file_age_days"].get("masterdata") is not None
                else "主数据文件缺失"
            ),
        },
    ]
    metrics = [
        {
            "id": "erp_master_entities",
            "label": "主数据实体（有效）",
            "value": f"{facts['active_entities']}/{facts['entities']}",
            "status": "pass" if facts["entities"] > 0 else "fail",
            "threshold": "≥ 1 个主数据实体",
            "source": "erp:masterdata",
        },
        {
            "id": "erp_orders_total",
            "label": "订单总数（最新状态去重）",
            "value": facts["orders_total"],
            "status": "pass" if facts["orders_total"] > 0 else "warn",
            "threshold": "≥ 1 笔订单",
            "source": "erp:orchestration",
        },
        {
            "id": "erp_orders_cancelled",
            "label": "已取消订单",
            "value": facts["orders_cancelled"],
            "status": "warn" if cancel_ratio > 0.5 else "pass",
            "threshold": "取消占比 ≤ 50%",
            "source": "erp:orchestration",
        },
        {
            "id": "erp_fulfillment_handoffs",
            "label": "履约交接记录",
            "value": facts["record_counts"].get("fulfillment_handoff", 0),
            "status": "pass" if facts["record_counts"].get("fulfillment_handoff", 0) > 0 else "warn",
            "threshold": "≥ 1 个履约交接",
            "source": "erp:orchestration",
        },
        {
            "id": "erp_shop_events",
            "label": "店面转化事件",
            "value": facts["shop_event_rows"],
            "status": "pass" if facts["shop_event_rows"] > 0 else "warn",
            "threshold": "≥ 1 条事件",
            "source": "erp:shop-events",
        },
    ]
    return _envelope(
        domain="erp",
        title="ERP（店面 / 订单 / 账本）· FACET solution ops",
        source="fd-erp-vertical-api:erp-solution-ops",
        checks=checks,
        signals=signals,
        metrics=metrics,
        honesty=[
            "读数直接聚合自 ERP 服务租户数据目录的 JSONL 台账（只读，不调用内核、不改库）",
            "匿名读面不返回客户/商品正文、租户标识、内部地址与凭据",
        ],
        generated_at=now,
    )


def collect_ecommerce_ops(settings: Any) -> dict[str, Any]:
    now = _now()
    facts = _collect_facts(Path(settings.data_path()), settings.tenant_id)
    products = int(facts["entity_kinds"].get("product", 0))
    retail_channel = str(getattr(settings, "retail_channel", None) or "")
    settlement = str(getattr(settings, "storefront_settlement", None) or "")
    payee = str(getattr(settings, "storefront_payee", None) or "")
    shop_age = facts["file_age_days"].get("shop_events")
    checks = [
        _check(
            "storefront_enabled",
            "零售店面渠道已启用",
            bool(retail_channel),
            f"retail_channel {'已配置' if retail_channel else '未配置'}",
        ),
        _check(
            "catalog_visible",
            "店面可售商品目录非空",
            products >= 1,
            f"{products} 个已建档商品可供店面投影",
        ),
        _check(
            "payment_instructions",
            "付款指引已配置（非在线代收）",
            bool(settlement and payee),
            f"结算方式 {'已配置' if settlement else '未配置'}；收款方指引 {'已配置' if payee else '未配置'}",
        ),
        _check(
            "shop_events_recorded",
            "店面转化事件已入账",
            facts["shop_event_rows"] >= 1,
            f"{facts['shop_event_rows']} 条事件（{_kind_summary(dict(facts['shop_events']))}）",
        ),
    ]
    signals = [
        {
            "id": "stock_levels",
            "label": "人工库存快照已设置",
            "ok": facts["stock_items"] > 0,
            "detail": f"{facts['stock_items']} 个 SKU 库存项" if facts["stock_items"] else "库存快照为空（尚未人工设定库存）",
        },
        {
            "id": "shop_event_freshness",
            "label": "店面事件新鲜度（≤ 14 天）",
            "ok": shop_age is not None and shop_age <= FRESH_DAYS,
            "detail": f"{shop_age} 天前更新" if shop_age is not None else "暂无店面事件",
        },
        {
            "id": "order_cancelled_ratio",
            "label": "订单取消占比",
            "ok": facts["orders_total"] == 0 or (facts["orders_cancelled"] / facts["orders_total"]) <= 0.5,
            "detail": f"{facts['orders_cancelled']}/{facts['orders_total']}",
        },
    ]
    metrics = [
        {
            "id": "storefront_products",
            "label": "店面可投影商品",
            "value": products,
            "status": "pass" if products > 0 else "fail",
            "threshold": "≥ 1 个商品",
            "source": "erp:masterdata",
        },
        {
            "id": "storefront_shop_events",
            "label": "店面转化事件",
            "value": facts["shop_event_rows"],
            "status": "pass" if facts["shop_event_rows"] > 0 else "warn",
            "threshold": "≥ 1 条事件",
            "source": "erp:shop-events",
        },
        {
            "id": "storefront_stock_items",
            "label": "人工库存 SKU 数",
            "value": facts["stock_items"],
            "status": "pass" if facts["stock_items"] > 0 else "warn",
            "threshold": "≥ 1 个 SKU",
            "source": "erp:stock",
        },
        {
            "id": "storefront_orders_total",
            "label": "订单总数（共用 ERP 台账）",
            "value": facts["orders_total"],
            "status": "info",
            "threshold": "展示口径",
            "source": "erp:orchestration",
        },
    ]
    return _envelope(
        domain="ecommerce",
        title="电商（店面）· FACET solution ops",
        source="fd-erp-vertical-api:ecommerce-solution-ops",
        checks=checks,
        signals=signals,
        metrics=metrics,
        honesty=[
            "读数直接聚合自 ERP 服务租户数据目录（商品/事件/库存台账，只读）",
            "库存为空或事件陈旧时如实标红；匿名读面不返回正文、内部地址与凭据",
        ],
        generated_at=now,
    )
