"""Hermetic tests for Phase 14.1 (#94) signal-liveness: compute_signal_health.

Pure — builds CandidateScore objects and checks the per-signal present/spread
stats, the inert classification (all_missing / zero_spread, binary exemption),
and the per-gate pass/fail/skip + fired counts. No Atlas, no network.
"""

from __future__ import annotations

from app.models.suggestion import CandidateScore, GateResult, SignalScore
from app.services.scoring_service import compute_signal_health


def _sig(name: str, raw: str, available: bool = True) -> SignalScore:
    return SignalScore(
        signal_name=name,
        raw_value=raw,
        normalized_score=50.0 if available else 0.0,
        weight=0.2,
        available=available,
    )


def _gate(name: str, *, passed: bool, skipped: bool = False) -> GateResult:
    return GateResult(gate_name=name, passed=passed, skipped=skipped)


def _cand(
    isin: str,
    signals: list[SignalScore],
    gates: list[GateResult] | None = None,
    gates_failed: int = 0,
) -> CandidateScore:
    return CandidateScore(
        isin=isin,
        symbol=isin[:6],
        name="X",
        sector="Y",
        composite_score=50.0,
        rank=1,
        confidence_score=80.0,
        signals=signals,
        gates=gates or [],
        gates_failed=gates_failed,
    )


def test_all_missing_signal_is_inert():
    cands = [
        _cand("INE000A01001", [_sig("news_net_sentiment", "", available=False)]),
        _cand("INE000A01002", [_sig("news_net_sentiment", "", available=False)]),
    ]
    health = compute_signal_health(cands)
    s = health["signals"]["news_net_sentiment"]
    assert s["present"] == 0
    assert s["inert"] is True
    assert s["inert_reason"] == "all_missing"
    assert "news_net_sentiment" in health["inert_signals"]


def test_flat_continuous_signal_is_inert():
    cands = [
        _cand("INE000A01001", [_sig("return_3m", "0.0000")]),
        _cand("INE000A01002", [_sig("return_3m", "0.0000")]),
        _cand("INE000A01003", [_sig("return_3m", "0.0000")]),
    ]
    health = compute_signal_health(cands)
    s = health["signals"]["return_3m"]
    assert s["spread"] == 0.0
    assert s["flat"] is True
    assert s["inert"] is True
    assert s["inert_reason"] == "zero_spread"


def test_varying_signal_not_inert():
    cands = [
        _cand("INE000A01001", [_sig("return_3m", "1.0")]),
        _cand("INE000A01002", [_sig("return_3m", "2.0")]),
        _cand("INE000A01003", [_sig("return_3m", "3.0")]),
    ]
    health = compute_signal_health(cands)
    s = health["signals"]["return_3m"]
    assert s["present"] == 3
    assert s["spread"] == 2.0
    assert s["mean"] == 2.0
    assert s["inert"] is False


def test_flat_binary_signal_not_inert():
    # is_ltcg_eligible is legitimately 0/100; all-100 is normal, not inert.
    cands = [
        _cand("INE000A01001", [_sig("is_ltcg_eligible", "100.0000")]),
        _cand("INE000A01002", [_sig("is_ltcg_eligible", "100.0000")]),
        _cand("INE000A01003", [_sig("is_ltcg_eligible", "100.0000")]),
    ]
    health = compute_signal_health(cands)
    s = health["signals"]["is_ltcg_eligible"]
    assert s["flat"] is True
    assert s["inert"] is False


def test_flat_with_too_few_samples_not_inert():
    cands = [
        _cand("INE000A01001", [_sig("pe_ratio", "10.0")]),
        _cand("INE000A01002", [_sig("pe_ratio", "10.0")]),
    ]
    health = compute_signal_health(cands)
    assert health["signals"]["pe_ratio"]["flat"] is True
    assert health["signals"]["pe_ratio"]["inert"] is False


def test_gate_counts_and_fired():
    cands = [
        _cand("INE000A01001", [], [_gate("debt_to_equity", passed=True)]),
        _cand("INE000A01002", [], [_gate("debt_to_equity", passed=False)]),
        _cand("INE000A01003", [], [_gate("debt_to_equity", passed=True, skipped=True)]),
    ]
    health = compute_signal_health(cands)
    g = health["gates"]["debt_to_equity"]
    assert g == {"passed": 1, "failed": 1, "skipped": 1, "fired": True}


def test_gate_never_fired_flag():
    cands = [_cand("INE000A01001", [], [_gate("earnings_proximity", passed=True)])]
    health = compute_signal_health(cands)
    assert health["gates"]["earnings_proximity"]["fired"] is False


def test_candidate_and_eligible_counts():
    cands = [
        _cand("INE000A01001", [], gates_failed=0),
        _cand("INE000A01002", [], gates_failed=1),
    ]
    health = compute_signal_health(cands)
    assert health["n_candidates"] == 2
    assert health["n_eligible"] == 1


def test_empty_candidates_is_safe():
    health = compute_signal_health([])
    assert health["n_candidates"] == 0
    assert health["signals"] == {}
    assert health["inert_signals"] == []


def test_neutral_flat_news_signals_not_inert():
    """#98 follow-up: a quiet week (velocity 1.0 / counts 0) is not a dead feed."""
    cands = [
        _cand(
            f"INE000A0100{i}",
            [
                _sig("news_story_velocity", "1.0000"),
                _sig("news_story_count", "0.0000"),
                _sig("high_severity_negative_count", "0.0000"),
            ],
        )
        for i in range(1, 5)
    ]
    health = compute_signal_health(cands)
    for name in ("news_story_velocity", "news_story_count", "high_severity_negative_count"):
        s = health["signals"][name]
        assert s["flat"] is True
        assert s["inert"] is False, name
    assert health["inert_signals"] == []


def test_news_signals_neutral_baseline_ok_but_nonneutral_flat_is_inert():
    # Quiet-week baseline values are legitimate for event-driven signals.
    for name, neutral in (
        ("news_story_velocity", "1.0000"),
        ("news_story_count", "0.0000"),
        ("high_severity_negative_count", "0.0000"),
        ("news_net_sentiment", "0.0000"),
    ):
        cands = [
            _cand(f"INE000A0100{i}", [_sig(name, neutral)]) for i in range(1, 5)
        ]
        assert compute_signal_health(cands)["signals"][name]["inert"] is False
    # A present-but-stuck non-neutral feed is suspicious and must be caught.
    stuck = [
        _cand(f"INE000A0100{i}", [_sig("news_net_sentiment", "42.0000")])
        for i in range(1, 5)
    ]
    health = compute_signal_health(stuck)
    assert health["signals"]["news_net_sentiment"]["inert"] is True
    assert health["signals"]["news_net_sentiment"]["inert_reason"] == "zero_spread"
    # A feed that is entirely MISSING for everyone is still dead.
    dead = [
        _cand(f"INE000A0100{i}", [_sig("news_net_sentiment", "", available=False)])
        for i in range(1, 5)
    ]
    assert compute_signal_health(dead)["signals"]["news_net_sentiment"]["inert"] is True


def test_optional_target_price_proximity_all_missing_not_inert():
    cands = [
        _cand("INE000A01001", [_sig("target_price_proximity", "", available=False)]),
        _cand("INE000A01002", [_sig("target_price_proximity", "", available=False)]),
    ]
    health = compute_signal_health(cands)
    assert health["signals"]["target_price_proximity"]["inert"] is False
    assert health["inert_signals"] == []
