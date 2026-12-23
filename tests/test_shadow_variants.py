"""Hermetic tests for the Phase 14.1 (#91) shadow-variant runner.

Covers: registry loading (status/direction/limit), shadow run persistence
(is_shadow + variant and tagged outcomes), and read-surface shadow exclusion.
No Atlas, no network, no LLM.
"""

from __future__ import annotations

from datetime import datetime

from bson import ObjectId

import app.services.suggestion_engine as se
from app.services.scoring_service import DEFAULT_CONFIG

NOW = datetime(2026, 12, 1)


def _buy_snapshot() -> se.BuySnapshot:
    return se.BuySnapshot(
        universe_size=1,
        excluded_held=0,
        excluded_rejected=0,
        excluded_acted=0,
        excluded_stale_data=0,
        candidates=[
            {"isin": "INE000A01001", "symbol": "AAA", "name": "A", "sector": "X"}
        ],
        fundamentals_by_isin={"INE000A01001": {"fetched_at": NOW}},
        price_history_by_isin={"INE000A01001": [{"date": NOW, "close": 100}]},
        news_signals_by_isin={"INE000A01001": {"has_news": False}},
        next_earnings_by_isin={},
    )


# ── registry loading ────────────────────────────────────────────────────


def test_load_shadow_variants_filters_direction_status_and_limit(fake_db):
    fake_db["scoring_variants"].seed(
        {"_id": "buy-shadow-1", "status": "shadow", "direction": "buy",
         "created_at": datetime(2026, 12, 1), "config": {}},
        {"_id": "buy-shadow-2", "status": "shadow", "direction": "buy",
         "created_at": datetime(2026, 12, 2), "config": {}},
        {"_id": "buy-champ", "status": "champion", "direction": "buy",
         "created_at": datetime(2026, 12, 3), "config": {}},
        {"_id": "sell-shadow", "status": "shadow", "direction": "sell",
         "created_at": datetime(2026, 12, 4), "config": {}},
    )
    got = se.load_shadow_variants("buy", max_n=1)
    assert [v["_id"] for v in got] == ["buy-shadow-2"]  # newest first, capped
    got_all = se.load_shadow_variants("buy", max_n=10)
    assert {v["_id"] for v in got_all} == {"buy-shadow-1", "buy-shadow-2"}


# ── shadow run persistence ──────────────────────────────────────────────


def test_run_shadows_for_direction_persists_shadow_run(fake_db):
    fake_db["scoring_variants"].seed(
        {
            "_id": "momentum-heavy",
            "status": "shadow",
            "direction": "buy",
            "config": {**DEFAULT_CONFIG, "version": "shadow-test"},
        }
    )
    runs = se.run_shadows_for_direction("buy", _buy_snapshot(), run_type="manual")
    assert len(runs) == 1
    run = runs[0]
    assert run.is_shadow is True
    assert run.variant == "momentum-heavy"
    assert run.scoring_version == "shadow-test"

    doc = fake_db["suggestion_runs"].find_one({"is_shadow": True})
    assert doc is not None
    assert doc["variant"] == "momentum-heavy"
    # Phase 14.1 (#92): shadows now create forward-scoring outcomes (tagged).
    outs = list(fake_db["suggestion_outcomes"].find({"variant": "momentum-heavy"}))
    assert len(outs) == 1
    assert outs[0]["scoring_version"] == "shadow-test"


def test_run_shadows_noop_without_registered_variants(fake_db):
    assert se.run_shadows_for_direction("buy", _buy_snapshot()) == []


def test_run_shadows_skips_variant_without_config(fake_db):
    fake_db["scoring_variants"].seed(
        {"_id": "empty", "status": "shadow", "direction": "buy", "config": {}}
    )
    assert se.run_shadows_for_direction("buy", _buy_snapshot()) == []
    assert fake_db["suggestion_runs"].count_documents({}) == 0


# ── read surfaces exclude shadows ───────────────────────────────────────


def test_engine_get_latest_run_excludes_shadows(fake_db):
    fake_db["suggestion_runs"].seed(
        {"_id": ObjectId(), "status": "success", "direction": "buy",
         "run_date": datetime(2026, 12, 1)},
        {"_id": ObjectId(), "status": "success", "direction": "buy",
         "run_date": datetime(2026, 12, 2), "is_shadow": True},
    )
    run = se.get_latest_run("buy")
    assert run is not None
    assert run["run_date"] == datetime(2026, 12, 1)


def test_router_list_excludes_shadows(fake_db):
    from app.routers.suggestions import list_suggestion_runs

    fake_db["suggestion_runs"].seed(
        {"_id": ObjectId(), "status": "success", "direction": "buy",
         "run_date": datetime(2026, 12, 1)},
        {"_id": ObjectId(), "status": "success", "direction": "buy",
         "run_date": datetime(2026, 12, 2), "is_shadow": True},
    )
    res = list_suggestion_runs(limit=20, skip=0, direction="buy")
    assert res["total"] == 1
    assert len(res["runs"]) == 1
