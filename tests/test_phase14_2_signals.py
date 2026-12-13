"""Hermetic tests for Phase 14.2 (#98) config-driven signal sets.

v1 (LEGACY_CONFIG_V1) is the pre-#98 baseline; v2 (DEFAULT_CONFIG) adds
forward P/E, PEG, profit margin, and beta. The harness scores them as
champion + shadow, so the signal-set switch must be config-driven.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.services.scoring_service import (
    DEFAULT_CONFIG,
    GROUP_SIGNALS,
    GROUP_SIGNALS_V2,
    LEGACY_CONFIG_V1,
    extract_signals,
    group_signals_for_config,
    score_candidates,
)

FUNDAMENTALS = {
    "return_on_equity": 0.20,
    "return_on_assets": 0.10,
    "operating_margin": 0.18,
    "debt_to_equity": 0.4,
    "pe_ratio": 20.0,
    "pb_ratio": 3.0,
    "earnings_growth_yoy": 0.15,
    "revenue_growth_yoy": 0.12,
    "pe_forward": 16.0,
    "peg_ratio": 1.1,
    "profit_margin": 0.14,
    "beta": 0.9,
    "market_cap": 1e13,
}


def test_v2_config_is_live_and_v1_is_legacy():
    assert DEFAULT_CONFIG["signal_set"] == "v2"
    assert "signal_set" not in LEGACY_CONFIG_V1
    assert group_signals_for_config(DEFAULT_CONFIG) is GROUP_SIGNALS_V2
    assert group_signals_for_config(LEGACY_CONFIG_V1) is GROUP_SIGNALS


def test_extract_signals_v2_adds_unused_fundamentals():
    v2 = extract_signals(FUNDAMENTALS, [], None, signal_set="v2")
    assert v2["pe_forward"] == 16.0
    assert v2["peg_ratio"] == 1.1
    assert v2["profit_margin"] == 0.14
    assert v2["beta"] == 0.9


def test_extract_signals_v1_omits_new_fields():
    v1 = extract_signals(FUNDAMENTALS, [], None)
    for field in ("pe_forward", "peg_ratio", "profit_margin", "beta"):
        assert field not in v1


def test_v2_groups_include_new_signals():
    assert set(GROUP_SIGNALS_V2["valuation"]) >= {"pe_forward", "peg_ratio"}
    assert set(GROUP_SIGNALS_V2["quality"]) >= {"profit_margin", "beta"}


def _prices() -> list[dict]:
    base = datetime(2026, 1, 1)
    return [{"date": base + timedelta(days=i), "close": 100 + i} for i in range(130)]


def _candidates():
    return [
        {"isin": "INE000A01001", "symbol": "AAA", "name": "A", "sector": "X"},
        {"isin": "INE000A01002", "symbol": "BBB", "name": "B", "sector": "X"},
    ]


def _score(config):
    return score_candidates(
        _candidates(),
        {"INE000A01001": dict(FUNDAMENTALS), "INE000A01002": dict(FUNDAMENTALS)},
        {"INE000A01001": _prices(), "INE000A01002": _prices()},
        {"INE000A01001": {"has_news": False}, "INE000A01002": {"has_news": False}},
        config=config,
        next_earnings_by_isin={},
    )


def test_v2_scoring_uses_new_signals():
    scored = _score(DEFAULT_CONFIG)
    names = {s.signal_name for s in scored[0].signals}
    assert {"pe_forward", "peg_ratio", "profit_margin", "beta"} <= names


def test_v1_scoring_omits_new_signals():
    scored = _score(LEGACY_CONFIG_V1)
    names = {s.signal_name for s in scored[0].signals}
    assert not ({"pe_forward", "peg_ratio", "profit_margin", "beta"} & names)
