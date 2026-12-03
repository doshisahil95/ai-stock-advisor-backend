"""Phase 14.0 (#86) — accuracy baseline: rank IC + history depth.

Hermetic (FakeCollection). Exercises the pure `spearman_ic` helper and the
`compute_system_performance` rank_ic / history additions. No Atlas, no network.
"""

from __future__ import annotations

from datetime import datetime

from bson import ObjectId

from app.models.suggestion import CandidateScore
from app.services.outcome_tracker import (
    compute_system_performance,
    create_outcomes_for_run,
    spearman_ic,
)


def _outcome(
    isin: str,
    score: float,
    excess_30d: float | None,
    direction: str = "buy",
    status: str = "open",
    suggested_at: datetime | None = None,
    variant: str | None = "champion",
) -> dict:
    doc = {
        "isin": isin,
        "symbol": isin[:6],
        "direction": direction,
        "tracking_status": status,
        "suggested_at": suggested_at or datetime(2026, 1, 1),
        "suggested_at_price": 100,
        "suggested_rank": 1,
        "suggested_composite_score": score,
    }
    if variant is not None:
        doc["variant"] = variant
    if excess_30d is not None:
        doc["excess_return_30d"] = excess_30d
    return doc


# ── spearman_ic (pure) ───────────────────────────────────────────────────


def test_spearman_perfect_positive():
    r = spearman_ic([1, 2, 3], [10, 20, 30])
    assert r is not None and round(r, 6) == 1.0


def test_spearman_perfect_negative():
    r = spearman_ic([1, 2, 3], [30, 20, 10])
    assert r is not None and round(r, 6) == -1.0


def test_spearman_ties_average_ranks():
    # xs has a tie -> average ranks; expected 1.5/sqrt(3) ~= 0.8660
    r = spearman_ic([1, 1, 2], [1, 2, 3])
    assert r is not None
    assert round(r, 3) == 0.866


def test_spearman_too_few_points_is_none():
    assert spearman_ic([1], [10]) is None
    assert spearman_ic([], []) is None


def test_spearman_constant_series_is_none():
    assert spearman_ic([5, 5, 5], [1, 2, 3]) is None
    assert spearman_ic([1, 2, 3], [7, 7, 7]) is None


# ── compute_system_performance (#86 additions) ──────────────────────────


def test_rank_ic_and_history_in_performance(fake_db):
    coll = fake_db["suggestion_outcomes"]
    # Higher score -> higher excess (perfect positive rank IC).
    coll.seed(
        _outcome("INE000A01001", 90.0, 8.0, suggested_at=datetime(2026, 1, 1)),
        _outcome("INE000A01002", 70.0, 4.0, suggested_at=datetime(2026, 1, 8)),
        _outcome("INE000A01003", 50.0, -1.0, suggested_at=datetime(2026, 1, 15)),
    )
    result = compute_system_performance(direction="buy")
    w = result["windows"]["30d"]
    assert w["samples"] == 3
    assert w["rank_ic_samples"] == 3
    assert w["rank_ic"] == 1.0
    assert result["oldest_suggested_at"] == datetime(2026, 1, 1).isoformat()
    assert result["newest_suggested_at"] == datetime(2026, 1, 15).isoformat()


def test_rank_ic_none_when_window_empty(fake_db):
    fake_db["suggestion_outcomes"].seed(_outcome("INE000A01001", 90.0, None))
    result = compute_system_performance(direction="buy")
    w = result["windows"]["30d"]
    assert w["samples"] == 0
    assert w["rank_ic"] is None
    assert w["rank_ic_samples"] == 0
    # history block still reflects the single (unmatured) outcome.
    assert result["oldest_suggested_at"] == datetime(2026, 1, 1).isoformat()


def test_create_outcomes_stamps_variant_and_scoring_version(fake_db):
    """#90: create_outcomes_for_run stamps variant/scoring_version so forward
    scoring is attributable to the parent run's scoring config."""
    run_id = ObjectId()
    cand = CandidateScore(
        isin="INE000A01001",
        symbol="TEST",
        name="Test Co",
        sector="Industrials",
        composite_score=61.5,
        rank=1,
        confidence_score=88.0,
        current_price=100,
    )
    n = create_outcomes_for_run(
        run_id,
        datetime(2026, 1, 1),
        [cand],
        direction="buy",
        variant="champion",
        scoring_version="1.0.0-unit2",
    )
    assert n == 1
    doc = fake_db["suggestion_outcomes"].find_one({"suggestion_run_id": run_id})
    assert doc is not None
    assert doc["variant"] == "champion"
    assert doc["scoring_version"] == "1.0.0-unit2"


def test_compute_system_performance_default_is_champion_only(fake_db):
    """#92: the default aggregate is champion-only (legacy no-variant docs count
    as champion) so shadows don't pollute the baseline; a slug filters one
    challenger; variant=None mixes all."""
    coll = fake_db["suggestion_outcomes"]
    coll.seed(
        _outcome("INE000A01001", 90.0, 8.0, variant="champion"),
        _outcome("INE000A01002", 70.0, 4.0, variant="challenger-x"),
        _outcome("INE000A01003", 50.0, -1.0, variant=None),  # legacy -> champion
    )
    champ = compute_system_performance(direction="buy")
    assert champ["windows"]["30d"]["samples"] == 2
    ch = compute_system_performance(direction="buy", variant="challenger-x")
    assert ch["windows"]["30d"]["samples"] == 1
    allv = compute_system_performance(direction="buy", variant=None)
    assert allv["windows"]["30d"]["samples"] == 3


def test_nifty_ew_return_memoized_by_dates(fake_db):
    """#92: the (from_date,to_date) cache avoids recomputing the NIFTY EW return."""
    from app.services import outcome_tracker as ot

    fake_db["prices_daily"].seed(
        {"isin": "INE000A01001", "date": datetime(2026, 1, 1), "close": 100},
        {"isin": "INE000A01001", "date": datetime(2026, 2, 1), "close": 110},
    )
    cache: dict = {}
    r1 = ot._compute_nifty100_ew_return(
        ["INE000A01001"], datetime(2026, 1, 1), datetime(2026, 2, 1), cache=cache
    )
    assert round(r1, 6) == 10.0
    # Poison the DB: a non-memoized recompute would now return None.
    fake_db["prices_daily"].delete_many({})
    r2 = ot._compute_nifty100_ew_return(
        ["INE000A01001"], datetime(2026, 1, 1), datetime(2026, 2, 1), cache=cache
    )
    assert r2 == r1
    assert round(cache[(datetime(2026, 1, 1), datetime(2026, 2, 1))], 6) == 10.0


def test_sell_rank_ic_uses_sign_flipped_excess(fake_db):
    # A sell pick whose stock FELL is GOOD. Raw excess_return = stock - nifty
    # is negative for a fall; the sign flip makes it positive, so a higher
    # score should pair with the flipped (good) outcome.
    coll = fake_db["suggestion_outcomes"]
    coll.seed(
        _outcome("INE000A01001", 90.0, -8.0, direction="sell"),
        _outcome("INE000A01002", 70.0, -4.0, direction="sell"),
        _outcome("INE000A01003", 50.0, 1.0, direction="sell"),
    )
    result = compute_system_performance(direction="sell")
    w = result["windows"]["30d"]
    # flipped excess: +8, +4, -1 -> perfectly correlated with score.
    assert w["rank_ic"] == 1.0
    assert w["avg_excess_return_pct"] == round((8 + 4 - 1) / 3, 2)
