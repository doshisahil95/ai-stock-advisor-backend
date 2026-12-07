"""Hermetic tests for the #98 follow-up: digest resilience to LLM failures.

When the dossier layer fails (narrative_unavailable), the email must NOT render
raw "(unavailable: api_error: ...)" strings as content; it shows a warning
banner + score/gate rows only. A normal dossier renders as before.
"""

from __future__ import annotations

from app.models.suggestion import CandidateScore, SuggestionRun
from app.services.digest_delivery import (
    _format_combined_email_html,
    _format_email_html,
    _format_email_text,
    _format_side_html,
)
from app.services.dossier_service import _empty_dossier


def _candidate(symbol: str = "PNB") -> CandidateScore:
    return CandidateScore(
        isin="INE000A01001",
        symbol=symbol,
        name="Test",
        sector="X",
        composite_score=63.3,
        rank=1,
        confidence_score=95.0,
        quality_score=45.0,
        valuation_score=66.0,
        momentum_score=81.0,
        news_score=65.0,
    )


def _run(direction: str = "buy") -> SuggestionRun:
    return SuggestionRun(
        run_date_ist="2026-12-06",
        direction=direction,
        status="success",
        universe_size=100,
        candidates_post_gates=52,
        top_candidates=[_candidate()],
    )


def _failed(direction: str = "buy") -> dict:
    return _empty_dossier("api_error: NotFoundError", direction=direction)


def _ok() -> dict:
    return {
        "isin": "INE000A01001",
        "symbol": "PNB",
        "narrative_unavailable": False,
        "plain_english_summary": "A solid public-sector bank.",
        "valuation_verdict": "reasonable",
        "valuation_rationale": "P/E of 8x is below the 5y median.",
        "hold_horizon": "medium",
        "hold_horizon_expected_move": "~15% over 6-9m",
        "hold_horizon_rationale": "Credit cycle tailwind.",
        "hold_horizon_review_trigger": "NPA spike.",
        "suggested_target": "Rs 130",
        "suggested_stop": "Rs 90",
        "suggested_stop_target_rationale": "Below the 52w low.",
    }


def test_failed_dossier_does_not_leak_error_strings_html():
    run = _run()
    html = _format_side_html(run, [_failed()], "=== BUY-SIDE ===", "#2563eb")
    assert "NotFoundError" not in html
    assert "api_error" not in html
    assert "Horizon" not in html  # the fake "medium" default must not render
    assert "Q=45" in html  # scores/gates still render


def test_failed_dossier_warns_and_hides_verdict_html():
    run = _run()
    html = _format_email_html(run, [_failed()])
    assert "Narrative unavailable for 1 of 1" in html
    assert "NotFoundError" not in html
    assert "Valuation: (unavailable" not in html


def test_failed_dossier_warns_and_hides_verdict_text():
    run = _run()
    text = _format_email_text(run, [_failed()])
    assert "narrative unavailable for 1 of 1" in text
    assert "NotFoundError" not in text
    assert "Valuation: (unavailable" not in text
    assert "Q=45" in text


def test_normal_dossier_still_renders():
    run = _run()
    html = _format_side_html(run, [_ok()], "=== BUY-SIDE ===", "#2563eb")
    assert "A solid public-sector bank." in html
    assert "Horizon:" in html
    assert "Target:" in html
    assert "Narrative unavailable" not in html


def test_combined_email_warns_when_all_dossiers_failed():
    buy, sell = _run("buy"), _run("sell")
    html = _format_combined_email_html(
        buy, [_failed("buy")], sell, [_failed("sell")]
    )
    assert "Narrative unavailable for 2 of 2" in html
    assert "NotFoundError" not in html
    assert "Horizon" not in html
