"""Hermetic tests for the Phase 14.1 (#91) shared market snapshot.

The snapshot builders orchestrate universe -> exclusion -> fetch ->
freshness-filter. This seeds the fake_db for the DB-backed steps
(universe / holdings / exclusions) and monkeypatches the four data-fetch
helpers in the suggestion_engine namespace, pinning `now` for deterministic
freshness. No Atlas, no network.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import app.services.suggestion_engine as se
from app.services.scoring_service import DEFAULT_CONFIG, DEFAULT_SELL_CONFIG

NOW = datetime(2026, 12, 1, 12, 0, 0)


def _seed_instruments(fake_db, *isin_symbols):
    fake_db["instruments"].seed(
        *[
            {
                "isin": isin,
                "symbol": sym,
                "exchange": "NSE",
                "name": sym,
                "in_nifty100": True,
            }
            for isin, sym in isin_symbols
        ]
    )


def _patch_data(monkeypatch, fundamentals, prices):
    monkeypatch.setattr(
        se,
        "get_fundamentals_bulk",
        lambda isins: {i: fundamentals[i] for i in isins if i in fundamentals},
    )
    monkeypatch.setattr(
        se,
        "load_price_histories",
        lambda isins, days=252: {i: prices.get(i, []) for i in isins},
    )
    monkeypatch.setattr(
        se,
        "compute_news_signals_bulk",
        lambda isins, window_days=30: {i: {"has_news": False} for i in isins},
    )
    monkeypatch.setattr(se, "get_next_earnings_bulk", lambda isins: {})


def test_build_buy_snapshot_orchestrates_and_filters_stale(fake_db, monkeypatch):
    _seed_instruments(
        fake_db,
        ("INE000A01001", "AAA"),
        ("INE000A01002", "BBB"),
        ("INE000A01003", "CCC"),
    )
    fresh = NOW - timedelta(days=1)
    stale = NOW - timedelta(days=30)
    fundamentals = {
        "INE000A01001": {"isin": "INE000A01001", "fetched_at": fresh},
        "INE000A01002": {"isin": "INE000A01002", "fetched_at": fresh},
        "INE000A01003": {"isin": "INE000A01003", "fetched_at": stale},
    }
    prices = {
        "INE000A01001": [{"date": fresh, "close": 100}],
        "INE000A01002": [{"date": fresh, "close": 200}],
        "INE000A01003": [{"date": fresh, "close": 300}],
    }
    _patch_data(monkeypatch, fundamentals, prices)

    snap = se.build_buy_snapshot(DEFAULT_CONFIG, now=NOW)

    assert snap.universe_size == 3
    assert snap.excluded_held == 0
    assert snap.excluded_rejected == 0
    assert snap.excluded_acted == 0
    assert snap.excluded_stale_data == 1
    assert {c["isin"] for c in snap.candidates} == {"INE000A01001", "INE000A01002"}
    # the fetch map keeps the full pull (including the stale name)
    assert set(snap.fundamentals_by_isin) == {
        "INE000A01001",
        "INE000A01002",
        "INE000A01003",
    }


def test_build_buy_snapshot_excludes_held(fake_db, monkeypatch):
    _seed_instruments(fake_db, ("INE000A01001", "AAA"), ("INE000A01002", "BBB"))
    fake_db["holdings"].seed({"isin": "INE000A01002", "deleted_at": None})
    fresh = NOW - timedelta(days=1)
    fundamentals = {
        "INE000A01001": {"isin": "INE000A01001", "fetched_at": fresh},
        "INE000A01002": {"isin": "INE000A01002", "fetched_at": fresh},
    }
    prices = {
        "INE000A01001": [{"date": fresh, "close": 100}],
        "INE000A01002": [{"date": fresh, "close": 200}],
    }
    _patch_data(monkeypatch, fundamentals, prices)

    snap = se.build_buy_snapshot(DEFAULT_CONFIG, now=NOW)
    assert snap.excluded_held == 1
    assert {c["isin"] for c in snap.candidates} == {"INE000A01001"}


def test_score_buy_snapshot_ranks_over_frozen_data(fake_db, monkeypatch):
    _seed_instruments(fake_db, ("INE000A01001", "AAA"), ("INE000A01002", "BBB"))
    fresh = NOW - timedelta(days=1)
    fundamentals = {
        "INE000A01001": {"isin": "INE000A01001", "fetched_at": fresh},
        "INE000A01002": {"isin": "INE000A01002", "fetched_at": fresh},
    }
    prices = {
        "INE000A01001": [{"date": fresh, "close": 100}],
        "INE000A01002": [{"date": fresh, "close": 200}],
    }
    _patch_data(monkeypatch, fundamentals, prices)

    snap = se.build_buy_snapshot(DEFAULT_CONFIG, now=NOW)
    scored = se.score_buy_snapshot(snap, DEFAULT_CONFIG)
    assert len(scored) == 2
    assert [s.rank for s in scored] == [1, 2]
    assert {s.isin for s in scored} == {"INE000A01001", "INE000A01002"}


def test_build_sell_snapshot_over_holdings(fake_db, monkeypatch):
    fake_db["holdings"].seed(
        {
            "isin": "INE000A01001",
            "symbol": "AAA",
            "quantity": 10,
            "invested_amount": 1000,
            "first_purchased_at": NOW - timedelta(days=100),
            "deleted_at": None,
        }
    )
    fresh = NOW - timedelta(days=1)
    fundamentals = {
        "INE000A01001": {"isin": "INE000A01001", "fetched_at": fresh},
    }
    prices = {"INE000A01001": [{"date": fresh, "close": 150}]}
    _patch_data(monkeypatch, fundamentals, prices)
    monkeypatch.setattr(
        se,
        "bulk_get_latest_prices",
        lambda isins: {"INE000A01001": {"close": 150}},
    )

    snap = se.build_sell_snapshot(DEFAULT_SELL_CONFIG, now=NOW)
    assert snap.universe_size == 1
    assert {c["isin"] for c in snap.candidates} == {"INE000A01001"}
    assert "INE000A01001" in snap.holdings_by_isin
    assert snap.portfolio_value == 10 * 150
