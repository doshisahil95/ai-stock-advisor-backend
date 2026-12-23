"""Phase 2 regressions: evaluator alignment/ambiguity, liveness, no-notify."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from bson import ObjectId

import app.services.suggestion_engine as se
from app.services.scoring_service import DEFAULT_CONFIG
from scripts.evaluate_variants import _load_outcome_index, _window_metrics
from scripts.cron_health_check import _signal_health_anomalies

D0 = datetime(2026, 12, 1)


def _outcome(
    isin: str,
    *,
    variant: str,
    run_id: ObjectId,
    score: float | None,
    excess: float | None,
    suggested_at: datetime = D0,
) -> dict:
    doc = {
        "isin": isin,
        "symbol": isin[:6],
        "direction": "buy",
        "tracking_status": "open",
        "suggestion_run_id": run_id,
        "suggested_at": suggested_at,
        "suggested_at_price": 100,
        "suggested_rank": 1,
        "variant": variant,
    }
    if score is not None:
        doc["suggested_composite_score"] = score
    if excess is not None:
        doc["excess_return_90d"] = excess
    return doc


def test_rank_ic_pairs_score_and_excess_together():
    champ_run = ObjectId()
    var_run = ObjectId()
    champ = {
        (D0.date(), "A"): _outcome(
            "A", variant="champion", run_id=champ_run, score=1.0, excess=1.0
        ),
        (D0.date(), "B"): _outcome(
            "B", variant="champion", run_id=champ_run, score=2.0, excess=2.0
        ),
        (D0.date(), "C"): _outcome(
            "C", variant="champion", run_id=champ_run, score=3.0, excess=3.0
        ),
    }
    var = {
        (D0.date(), "A"): _outcome(
            "A", variant="v", run_id=var_run, score=1.0, excess=10.0
        ),
        # Missing score must not shift the following score onto B's excess.
        (D0.date(), "B"): _outcome(
            "B", variant="v", run_id=var_run, score=None, excess=20.0
        ),
        (D0.date(), "C"): _outcome(
            "C", variant="v", run_id=var_run, score=3.0, excess=30.0
        ),
    }
    win = _window_metrics(champ, var, 90, False)
    assert win["variant_samples"] == 3
    assert win["variant_rank_ic"] == 1.0


def test_same_day_multiple_runs_are_excluded(fake_db):
    day = D0
    run_a, run_b = ObjectId(), ObjectId()
    fake_db["suggestion_outcomes"].seed(
        _outcome("A", variant="champion", run_id=run_a, score=1, excess=1,
                 suggested_at=day),
        _outcome("B", variant="champion", run_id=run_b, score=2, excess=2,
                 suggested_at=day + timedelta(hours=1)),
    )
    assert _load_outcome_index("buy", "champion") == {}


def test_signal_health_exception_becomes_f4_anomaly(monkeypatch):
    import scripts.cron_health_check as chc

    class SundayDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(chc, "datetime", SundayDatetime)
    monkeypatch.setattr(
        "scripts.check_signal_health.evaluate_direction",
        lambda direction: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    checked, anomalies = _signal_health_anomalies()
    assert checked is True
    assert len(anomalies) == 2
    assert all("SIGNAL HEALTH CHECK FAILED" in a for a in anomalies)
    assert all("boom" in a for a in anomalies)


def _snapshot() -> se.BuySnapshot:
    return se.BuySnapshot(
        universe_size=1,
        excluded_held=0,
        excluded_rejected=0,
        excluded_acted=0,
        excluded_stale_data=0,
        candidates=[
            {"isin": "INE000A01001", "symbol": "AAA", "name": "A", "sector": "X"}
        ],
        fundamentals_by_isin={"INE000A01001": {"fetched_at": D0}},
        price_history_by_isin={
            "INE000A01001": [{"date": D0, "close": 100}]
        },
        news_signals_by_isin={"INE000A01001": {"has_news": False}},
        next_earnings_by_isin={},
    )


def test_champion_version_resolved_from_live_promoted_slug(fake_db):
    from scripts.evaluate_variants import _live_champion_versions, evaluate_variant

    # The old fixed slug `champion` is no longer the live champion.
    fake_db["scoring_variants"].seed(
        {
            "_id": "champion",
            "status": "retired",
            "direction": "buy",
            "config": {"version": "old-default"},
        },
        {
            "_id": "v5-baseline",
            "status": "champion",
            "direction": "buy",
            "config": {"version": "5.0.0-phase14.2"},
            "updated_at": D0,
        },
    )
    fake_db["suggestion_outcomes"].seed(
        _outcome("A", variant="v5-baseline", run_id=ObjectId(), score=1, excess=1),
        _outcome("A", variant="challenger", run_id=ObjectId(), score=1, excess=2),
    )
    versions = _live_champion_versions(("buy",))
    assert versions == {"buy": "5.0.0-phase14.2"}
    ev, _ = evaluate_variant(
        {"_id": "challenger", "config": {"version": "6.0.0"}},
        "buy",
        versions["buy"],
        D0,
        dry_run=True,
    )
    assert ev.champion_scoring_version == "5.0.0-phase14.2"


def test_retire_update_is_direction_scoped(fake_db):
    from scripts.evaluate_variants import evaluate_variant

    # A same-slug document for another direction must not be retired.
    fake_db["scoring_variants"].seed(
        {"_id": "shared", "status": "shadow", "direction": "sell"}
    )
    eval_day = D0 + timedelta(days=84)
    shared_run, champion_run = ObjectId(), ObjectId()
    for i in range(30):
        fake_db["suggestion_outcomes"].seed(
            _outcome(
                f"A{i}", variant="shared", run_id=shared_run, score=1, excess=-5,
                suggested_at=D0,
            ),
            _outcome(
                f"A{i}", variant="champion", run_id=champion_run, score=1, excess=0,
                suggested_at=D0,
            ),
        )
    evaluation, _ = evaluate_variant(
        {"_id": "shared", "config": {"version": "x"}, "direction": "buy"},
        "buy",
        "champ",
        eval_day,
    )
    assert evaluation.decision == "retire"
    assert fake_db["scoring_variants"].find_one({"_id": "shared"})["status"] == "shadow"


def test_manual_no_notify_creates_no_outcome(fake_db):
    run = se.run_suggestions(
        config=DEFAULT_CONFIG,
        run_type="manual",
        direction="buy",
        notify=False,
        skip_dossiers=True,
        snapshot=_snapshot(),
        create_outcomes=False,
    )
    assert run.top_candidates
    assert fake_db["suggestion_runs"].count_documents({}) == 1
    assert fake_db["suggestion_outcomes"].count_documents({}) == 0


def test_manual_no_notify_creates_no_outcome_even_with_notify_true(fake_db):
    run = se.run_suggestions(
        config=DEFAULT_CONFIG,
        run_type="manual",
        direction="buy",
        notify=True,
        skip_dossiers=True,
        snapshot=_snapshot(),
        create_outcomes=False,
    )
    assert run.top_candidates
    assert fake_db["suggestion_runs"].count_documents({}) == 1
    assert fake_db["suggestion_outcomes"].count_documents({}) == 0


def test_shadow_no_notify_creates_no_outcome(fake_db):
    fake_db["scoring_variants"].seed(
        {
            "_id": "v6-test",
            "status": "shadow",
            "direction": "buy",
            "config": {**DEFAULT_CONFIG, "version": "v6-test"},
        }
    )
    runs = se.run_shadows_for_direction(
        "buy", _snapshot(), run_type="manual", create_outcomes=False
    )
    assert len(runs) == 1
    assert fake_db["suggestion_runs"].count_documents({"is_shadow": True}) == 1
    assert fake_db["suggestion_outcomes"].count_documents({}) == 0
