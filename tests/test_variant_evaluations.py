"""Hermetic tests for the Phase 14.1 (#93) variant evaluator + promotion gate.

Covers the pure `decide` rule, the pairing/turnover/weeks helpers, and the
`evaluate_variant` integration against the FakeCollection harness (insufficient
data, retire-losers-early with a registry status flip, promote writes a doc but
does NOT auto-promote, and --dry-run writes nothing). No Atlas, no network.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from scripts.evaluate_variants import (
    RULE,
    _turnover_pct,
    _weeks_observed,
    decide,
    evaluate_variant,
)

NOW = datetime(2026, 12, 1)
DATE0 = NOW - timedelta(days=84)  # exactly 12 weeks before NOW


def _outcome(
    isin: str,
    *,
    variant: str | None,
    score: float,
    excess_90d: float,
    direction: str = "buy",
    suggested_at: datetime = DATE0,
) -> dict:
    doc = {
        "isin": isin,
        "symbol": isin[:6],
        "direction": direction,
        "tracking_status": "open",
        "suggested_at": suggested_at,
        "suggested_at_price": 100,
        "suggested_rank": 1,
        "suggested_composite_score": score,
        "excess_return_90d": excess_90d,
    }
    if variant is not None:
        doc["variant"] = variant
    return doc


def _isin(i: int) -> str:
    return f"INE{i:09d}"


# ── decide (pure) ───────────────────────────────────────────────────────


def test_decide_insufficient_weeks():
    d, r = decide(5.0, {"paired_samples": 100}, 0.5, 0.1)
    assert d == "insufficient_data"
    assert any("weeks_observed" in x for x in r)


def test_decide_insufficient_paired_samples():
    d, _ = decide(20.0, {"paired_samples": 5}, 0.5, 0.1)
    assert d == "insufficient_data"


def test_decide_retire_when_ci_entirely_below_zero():
    win = {"paired_samples": 50, "ci_high_pct": -1.2, "ci_low_pct": -4.0}
    d, r = decide(15.0, win, -0.3, 0.2)
    assert d == "retire"
    assert any("confidently worse" in x for x in r)


def test_decide_promote_when_all_criteria_met():
    win = {
        "paired_samples": 50,
        "mean_paired_diff_pct": 1.5,
        "ci_low_pct": 0.4,
        "ci_high_pct": 2.6,
        "turnover_pct": 20.0,
    }
    d, r = decide(15.0, win, 0.30, 0.10)
    assert d == "promote"
    assert r == ["all pre-registered criteria met"]


def test_decide_keep_shadow_when_not_improving():
    win = {
        "paired_samples": 50,
        "mean_paired_diff_pct": -0.5,
        "ci_low_pct": -2.0,
        "ci_high_pct": 1.0,
        "turnover_pct": 20.0,
    }
    d, r = decide(15.0, win, 0.10, 0.20)
    assert d == "keep_shadow"
    assert len(r) >= 2


# ── pure helpers ────────────────────────────────────────────────────────


def test_turnover_pct_measures_dropped_champion_picks():
    champ = {(DATE0, _isin(i)): {} for i in range(10)}
    # challenger drops 3 of the champion's 10 -> 30%.
    var = {(DATE0, _isin(i)): {} for i in range(3, 10)}
    assert _turnover_pct(champ, var) == 30.0


def test_weeks_observed_from_earliest_outcome():
    # Keys are (calendar date, isin) — the pairing key built by _date_key.
    idx = {(DATE0.date(), _isin(0)): {}, ((NOW - timedelta(days=7)).date(), _isin(1)): {}}
    assert _weeks_observed(idx, NOW) == 12.0
    assert _weeks_observed({}, NOW) == 0.0


# ── evaluate_variant integration ────────────────────────────────────────


def _seed_variant(fake_db, slug: str, status: str = "shadow") -> dict:
    doc = {"_id": slug, "status": status, "direction": "buy", "config": {"version": "v-" + slug}}
    fake_db["scoring_variants"].seed(doc)
    return doc


def test_evaluate_variant_insufficient_data_writes_doc_no_flip(fake_db):
    vdoc = _seed_variant(fake_db, "newbie")
    # 3 paired outcomes only -> insufficient paired samples.
    for i in range(3):
        fake_db["suggestion_outcomes"].seed(
            _outcome(_isin(i), variant="champion", score=50.0, excess_90d=1.0),
            _outcome(_isin(i), variant="newbie", score=60.0, excess_90d=2.0),
        )
    ev, prev = evaluate_variant(vdoc, "buy", "champ-v", NOW)
    assert ev.decision == "insufficient_data"
    assert prev is None
    saved = fake_db["variant_evaluations"].find_one({"variant": "newbie"})
    assert saved is not None
    assert saved["decision"] == "insufficient_data"
    # status unchanged
    assert fake_db["scoring_variants"].find_one({"_id": "newbie"})["status"] == "shadow"


def test_evaluate_variant_retires_confident_loser(fake_db):
    vdoc = _seed_variant(fake_db, "loser")
    for i in range(30):
        fake_db["suggestion_outcomes"].seed(
            _outcome(_isin(i), variant="champion", score=50.0, excess_90d=0.0),
            _outcome(_isin(i), variant="loser", score=40.0, excess_90d=-5.0),
        )
    ev, _ = evaluate_variant(vdoc, "buy", "champ-v", NOW)
    assert ev.decision == "retire"
    # "retire losers early": the registry status is flipped to retired.
    assert fake_db["scoring_variants"].find_one({"_id": "loser"})["status"] == "retired"


def test_evaluate_variant_no_retire_keeps_status(fake_db):
    vdoc = _seed_variant(fake_db, "loser2")
    for i in range(30):
        fake_db["suggestion_outcomes"].seed(
            _outcome(_isin(i), variant="champion", score=50.0, excess_90d=0.0),
            _outcome(_isin(i), variant="loser2", score=40.0, excess_90d=-5.0),
        )
    ev, _ = evaluate_variant(vdoc, "buy", "champ-v", NOW, allow_retire=False)
    assert ev.decision == "retire"  # decision recorded ...
    # ... but the registry is NOT mutated.
    assert fake_db["scoring_variants"].find_one({"_id": "loser2"})["status"] == "shadow"


def test_evaluate_variant_promote_writes_doc_but_does_not_auto_promote(fake_db):
    vdoc = _seed_variant(fake_db, "winner")
    for i in range(30):
        fake_db["suggestion_outcomes"].seed(
            # champion: score inversely ranks excess -> IC = -1
            _outcome(_isin(i), variant="champion", score=float(29 - i), excess_90d=float(i)),
            # winner: score ranks excess -> IC = +1, and beats champion by +2
            _outcome(_isin(i), variant="winner", score=float(i), excess_90d=float(i + 2)),
        )
    ev, _ = evaluate_variant(vdoc, "buy", "champ-v", NOW)
    assert ev.decision == "promote"
    assert fake_db["variant_evaluations"].find_one({"variant": "winner"}) is not None
    # promotion is user-only (#96): the evaluator never flips status.
    assert fake_db["scoring_variants"].find_one({"_id": "winner"})["status"] == "shadow"


def test_evaluate_variant_dry_run_writes_nothing(fake_db):
    vdoc = _seed_variant(fake_db, "dry")
    for i in range(30):
        fake_db["suggestion_outcomes"].seed(
            _outcome(_isin(i), variant="champion", score=50.0, excess_90d=0.0),
            _outcome(_isin(i), variant="dry", score=40.0, excess_90d=-5.0),
        )
    evaluate_variant(vdoc, "buy", "champ-v", NOW, dry_run=True)
    assert fake_db["variant_evaluations"].count_documents({}) == 0
    assert fake_db["scoring_variants"].find_one({"_id": "dry"})["status"] == "shadow"


def test_rule_constants_are_frozen():
    assert RULE["min_weeks"] == 12
    assert RULE["min_paired_samples"] == 30
    assert RULE["ci_level"] == 0.95
    assert RULE["decision_window_days"] == 90
