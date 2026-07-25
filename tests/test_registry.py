"""Registry schema 测试（M0 验收的一部分）。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from engine.registry import SymbolSpec, load_symbol

ROOT = Path(__file__).resolve().parents[1]


def test_xauusd_yaml_validates():
    spec = load_symbol(ROOT / "symbols/XAUUSD.yaml")
    assert spec.symbol == "XAUUSD"
    assert spec.account_margin_mode == "hedging"
    assert spec.market_structure_doc == "docs/market-structure/xauusd.md"
    assert (ROOT / spec.market_structure_doc).exists()


def test_xauusd_unverified_report():
    spec = load_symbol(ROOT / "symbols/XAUUSD.yaml")
    # 待核实清单必须如实反映 null 字段（M0 允许 null，但不允许被静默吞掉）
    assert set(spec.unverified_fields()) == {
        "max_lot",
        "stops_level_points",
        "freeze_level_points",
        "swap.long",
        "swap.short",
        "swap.triple_day",
    }
    # comex_settle 已于 2026-07-25 对照 CME SER-9637 核实（commit 1d269df），
    # 不再在未核实清单中；六个合约规格字段仍待 FTMO MT5 specification
    assert spec.unverified_events() == []


def test_regime_breaks_match_market_structure_doc():
    spec = load_symbol(ROOT / "symbols/XAUUSD.yaml")
    ids = {b.id for b in spec.regime_breaks}
    assert {
        "lbma_electronic",
        "covid_liquidity",
        "ukraine_sanctions",
        "fed_hiking",
        "cb_gold_regime",
    } <= ids
    # 2015-03-20 断点必须存在且早于 tick 数据要求的起点检查（M1 验收依赖）
    lbma = next(b for b in spec.regime_breaks if b.id == "lbma_electronic")
    assert str(lbma.start) == "2015-03-20"


def _minimal(**overrides):
    base = {
        "symbol": "TEST",
        "asset_class": "metal",
        "base_ccy": "XAU",
        "quote_ccy": "USD",
        "profit_ccy": "USD",
        "margin_ccy": "USD",
        "tick_size": 0.01,
        "tick_value": 1.0,
        "contract_size": 100,
        "min_lot": 0.01,
        "lot_step": 0.01,
        "max_lot": None,
        "stops_level_points": None,
        "freeze_level_points": None,
        "filling_modes": ["IOC"],
        "account_margin_mode": "hedging",
        "swap": {
            "mode": "points",
            "long": None,
            "short": None,
            "triple_day": None,
            "charge_time": "17:00 America/New_York",
        },
        "spec_valid_from": "2026-07-25",
        "broker_aliases": {"ftmo": "TEST"},
        "sessions": [],
        "structural_events": [],
        "regime_breaks": [],
        "data_sources": {"tick": {"provider": "dukascopy", "symbol": "TEST", "start": "2010-01-01"}},
        "market_structure_doc": "docs/market-structure/test.md",
    }
    base.update(overrides)
    return base


def test_event_without_source_url_rejected():
    bad = _minimal(structural_events=[
        {"id": "x", "schedule": "15:00 Europe/London", "kind": "benchmark_auction",
         "last_verified": None}  # 缺 source_url
    ])
    with pytest.raises(ValidationError):
        SymbolSpec.model_validate(bad)


def test_bad_timezone_rejected():
    bad = _minimal(sessions=[{"id": "x", "tz": "Europe/Londonn", "open": "08:00", "close": "16:30"}])
    with pytest.raises(ValidationError):
        SymbolSpec.model_validate(bad)


def test_triple_day_must_be_weekday_or_null():
    bad = _minimal()
    bad["swap"]["triple_day"] = "someday"
    with pytest.raises(ValidationError):
        SymbolSpec.model_validate(bad)


def test_unknown_field_rejected():
    with pytest.raises(ValidationError):
        SymbolSpec.model_validate(_minimal(surprise_field=1))
