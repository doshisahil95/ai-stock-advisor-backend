"""Hermetic tests for Phase 14.2 (#98/#99) config-driven signal sets.

v1 (LEGACY_CONFIG_V1) is the pre-#98 baseline; v2 adds unused fundamentals;
v3 adds relative strength; v4 adds risk-adjusted momentum; v5 adds volatility
/ drawdown factors; v6 (DEFAULT_CONFIG) adds volume surge. The harness scores
champion + shadows on the same snapshot, so the signal-set switch must be
config-driven.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.services.price_service import compute_ew_return_from_histories
from app.services.scoring_service import (
    DEFAULT_CONFIG,
    GROUP_SIGNALS,
    GROUP_SIGNALS_V2,
    GROUP_SIGNALS_V3,
    GROUP_SIGNALS_V4,
    GROUP_SIGNALS_V5,
    GROUP_SIGNALS_V6,
    LEGACY_CONFIG_V1,
    LEGACY_CONFIG_V2,
    LEGACY_CONFIG_V5,
    _price_risk_metrics,
    _risk_adjusted_momentum,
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


def test_v6_config_is_live_and_baselines_are_legacy():
    assert DEFAULT_CONFIG["signal_set"] == "v6"
    assert LEGACY_CONFIG_V5["signal_set"] == "v5"
    assert LEGACY_CONFIG_V2["signal_set"] == "v2"
    assert "signal_set" not in LEGACY_CONFIG_V1
    assert group_signals_for_config(DEFAULT_CONFIG) is GROUP_SIGNALS_V6
    assert group_signals_for_config(LEGACY_CONFIG_V5) is GROUP_SIGNALS_V5
    assert group_signals_for_config(LEGACY_CONFIG_V2) is GROUP_SIGNALS_V2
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
    # newest first (index 0 = latest close 129), matching get_price_history.
    base = datetime(2026, 1, 1)
    return [
        {"date": base + timedelta(days=129 - i), "close": 129 - i}
        for i in range(130)
    ]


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


def test_v3_scoring_uses_new_signals():
    scored = _score(DEFAULT_CONFIG)
    names = {s.signal_name for s in scored[0].signals}
    assert {
        "pe_forward",
        "peg_ratio",
        "profit_margin",
        "beta",
        "relative_strength_3m",
        "relative_strength_6m",
        "risk_adjusted_momentum",
        "volatility_annualized",
        "downside_deviation",
        "max_drawdown_pct",
        "volume_surge",
    } <= names


def test_cumulative_v4_v5_v6_score_with_benchmark_returns():
    # Newest-first benchmark: index 0=110, 63=105, 126=100.
    bench_hist = {
        "N1": (
            [{"close": 110}]
            + [{"close": 108}] * 62
            + [{"close": 105}]
            + [{"close": 103}] * 62
            + [{"close": 100}]
        ),
    }
    for config in (
        {**DEFAULT_CONFIG, "signal_set": "v4"},
        {**DEFAULT_CONFIG, "signal_set": "v5"},
        {**DEFAULT_CONFIG, "signal_set": "v6"},
    ):
        scored = score_candidates(
            _candidates(),
            {"INE000A01001": dict(FUNDAMENTALS), "INE000A01002": dict(FUNDAMENTALS)},
            {"INE000A01001": _prices(), "INE000A01002": _prices()},
            {"INE000A01001": {"has_news": False}, "INE000A01002": {"has_news": False}},
            config=config,
            next_earnings_by_isin={},
            benchmark_price_history_by_isin=bench_hist,
            benchmark_isins=["N1"],
        )
        sig = {s.signal_name: s for s in scored[0].signals}
        assert sig["relative_strength_3m"].available is True
        assert sig["relative_strength_6m"].available is True


def test_adjusted_close_drives_signal_math_but_raw_close_is_latest():
    history = [{"close": 50, "adj_close": 100}]
    history += [{"close": 100, "adj_close": 100}] * 62
    history += [{"close": 100, "adj_close": 50}]
    sig = extract_signals(FUNDAMENTALS, history, None, signal_set="v6")
    assert sig["_latest_close"] == 50
    assert sig["return_3m"] == 100.0


def test_v1_scoring_omits_new_signals():
    scored = _score(LEGACY_CONFIG_V1)
    names = {s.signal_name for s in scored[0].signals}
    assert not ({"pe_forward", "peg_ratio", "profit_margin", "beta"} & names)


def test_relative_strength_is_stock_minus_benchmark():
    # Stock doubles the benchmark's 3m return -> positive relative strength.
    bench_hist = {"INE000N01001": [{"close": 163}, {"close": 100}] + [{}] * 62}
    bench_hist["INE000N01002"] = [{"close": 163}, {"close": 100}] + [{}] * 62
    bench_isins = ["INE000N01001", "INE000N01002"]
    bench_3m = compute_ew_return_from_histories(bench_hist, bench_isins, 1)
    assert round(bench_3m, 2) == 63.0

    sig = extract_signals(
        FUNDAMENTALS,
        _prices(),
        None,
        signal_set="v3",
        benchmark_returns={"3m": bench_3m, "6m": None},
    )
    # newest-first prices 129..66 -> index 63 = 66, so return_3m = 95.45%.
    assert round(sig["return_3m"], 2) == 95.45
    assert round(sig["relative_strength_3m"], 2) == 32.45
    assert sig["relative_strength_6m"] is None


def test_v1_has_no_relative_strength():
    sig = extract_signals(FUNDAMENTALS, _prices(), None, signal_set="v1")
    assert "relative_strength_3m" not in sig
    assert "relative_strength_6m" not in sig


def test_v3_groups_include_relative_strength():
    assert set(GROUP_SIGNALS_V3["momentum"]) >= {
        "relative_strength_3m",
        "relative_strength_6m",
    }


def test_v4_groups_include_risk_adjusted_momentum():
    assert "risk_adjusted_momentum" in GROUP_SIGNALS_V4["momentum"]


def test_risk_adjusted_momentum_prefers_smoother_trend():
    # Same 3m return, but one series is a straight line (zero-ish vol) and the
    # other oscillates -> the smoother one scores higher.
    smooth = [{"close": 100 + i} for i in range(64, 0, -1)]
    choppy = [
        {"close": 100 + i + (10 if i % 2 else -10)} for i in range(64, 0, -1)
    ]
    smooth_score = _risk_adjusted_momentum(29.0, smooth)
    choppy_score = _risk_adjusted_momentum(29.0, choppy)
    assert smooth_score is not None and choppy_score is not None
    assert smooth_score > choppy_score


def test_risk_adjusted_momentum_none_without_enough_history():
    assert _risk_adjusted_momentum(10.0, [{"close": 100}]) is None
    assert _risk_adjusted_momentum(None, [{"close": 100}] * 64) is None


def test_v5_groups_include_risk_factors():
    assert {"volatility_annualized", "downside_deviation", "max_drawdown_pct"} <= set(
        GROUP_SIGNALS_V5["quality"]
    )


def test_price_risk_metrics_shape_and_signs():
    # A monotone rise: no drawdown, no downside deviation, volatility > 0.
    rising = [{"close": 100 + i} for i in range(64, 0, -1)]
    m = _price_risk_metrics(rising)
    assert m["max_drawdown_pct"] == 0.0
    assert m["downside_deviation"] == 0.0
    assert m["volatility_annualized"] is not None

    # Persistent -1% daily losses: target downside deviation must be nonzero.
    falling = [{"close": 100 * (0.99 ** (63 - i))} for i in range(64)]
    m_fall = _price_risk_metrics(falling)
    assert m_fall["downside_deviation"] is not None
    assert m_fall["downside_deviation"] > 0

    # Newest-first: started at 50 (newest), was 100 before -> a 50% drawdown.
    drop = [{"close": 50}] * 34 + [{"close": 100}] * 30
    m2 = _price_risk_metrics(drop)
    assert m2["max_drawdown_pct"] is not None
    assert m2["max_drawdown_pct"] < 0


def test_price_risk_metrics_none_without_history():
    assert _price_risk_metrics([]) == {
        "volatility_annualized": None,
        "downside_deviation": None,
        "max_drawdown_pct": None,
    }


def test_v6_groups_include_volume_surge():
    assert "volume_surge" in GROUP_SIGNALS_V6["momentum"]


def test_volume_surge_uses_20d_average():
    # Newest-first: today 200 vs prior 20 sessions averaging 100 -> 2.0x.
    history = [{"close": 100, "volume": 200}] + [
        {"close": 100, "volume": 100} for _ in range(20)
    ]
    sig = extract_signals(FUNDAMENTALS, history, None, signal_set="v6")
    assert sig["volume_surge"] == 2.0


def test_volume_surge_none_without_enough_history():
    sig = extract_signals(
        FUNDAMENTALS, [{"close": 100, "volume": 5}] * 10, None, signal_set="v6"
    )
    assert sig["volume_surge"] is None
