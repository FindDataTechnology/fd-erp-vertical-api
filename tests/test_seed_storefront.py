"""店面种子脚本（change storefront-multi-tenant-publishing 的配套）：幂等且能下单。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

SPEC = Path(__file__).resolve().parents[1] / "scripts" / "seed_storefront.py"


def _load(monkeypatch, tmp_path):
    monkeypatch.setenv("ERP_TENANT_ID", "shop_demo")
    monkeypatch.setenv("ERP_RETAIL_CHANNEL", "retail-online")
    monkeypatch.setenv("ERP_API_DATA_DIR", str(tmp_path / "data"))
    spec = importlib.util.spec_from_file_location("seed_storefront", SPEC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_seed_idempotent_and_sellable(monkeypatch, tmp_path, capsys):
    mod = _load(monkeypatch, tmp_path)
    assert mod.main([]) == 0
    first = capsys.readouterr().out
    assert "product:SKU-SHOP-001: created" in first
    assert "retail-price:SKU-SHOP-001: created" in first

    assert mod.main([]) == 0
    second = capsys.readouterr().out
    assert "created" not in second

    from fd_erp_vertical_api.config import Settings
    from fd_erp_vertical_templates.masterdata import MasterData
    from fd_erp_vertical_templates.pricing import PricingRuleBook

    s = Settings.from_env()
    master = MasterData(s.tenant_id, s.data_path())
    pricing = PricingRuleBook(s.tenant_id, s.data_path(), master)
    price = pricing.resolve_retail_price("shop_demo", "retail-online",
                                         "SKU-SHOP-001", "2026-11-29")
    assert price["sellable"] is True and price["unit_price"] == "128"
