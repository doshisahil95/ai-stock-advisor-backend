"""Hermetic tests for Phase 14.1 (#95) fundamentals history snapshots.

refresh_one upserts the latest-only doc AND appends an immutable snapshot to
instruments_fundamentals_history. Network is stubbed via monkeypatch; the
history append is best-effort (a failure must not break the live refresh).
"""

from __future__ import annotations

import app.db.client as db_client
from app.services import fundamentals_service as fs

_INFO = {
    "longName": "Test Co",
    "sector": "Technology",
    "industry": "Software",
    "trailingPE": 20.0,
    "returnOnEquity": 0.18,
    "debtToEquity": 47.5,
    "marketCap": 123456789,
}


def test_refresh_one_appends_history_and_keeps_latest_singleton(fake_db, monkeypatch):
    monkeypatch.setattr(fs, "fetch_one_yfinance", lambda symbol, exchange="NSE": dict(_INFO))

    d1 = fs.refresh_one("INE000A01001", "TEST")
    d2 = fs.refresh_one("INE000A01001", "TEST")
    assert d1 is not None and d2 is not None

    # latest-only surface stays a single doc (upsert)
    assert fake_db["instruments_fundamentals"].count_documents({"isin": "INE000A01001"}) == 1
    # history is append-only: two refreshes -> two snapshots
    hist = list(fake_db["instruments_fundamentals_history"].find({"isin": "INE000A01001"}))
    assert len(hist) == 2
    # each snapshot has its own _id
    assert len({doc["_id"] for doc in hist}) == 2


def test_history_snapshot_carries_signal_fields(fake_db, monkeypatch):
    monkeypatch.setattr(fs, "fetch_one_yfinance", lambda symbol, exchange="NSE": dict(_INFO))
    fs.refresh_one("INE000A01001", "TEST")
    snap = fake_db["instruments_fundamentals_history"].find_one({"isin": "INE000A01001"})
    assert snap is not None
    assert snap["return_on_equity"] is not None
    assert "return_on_equity" in snap["fields_present"]


def test_history_append_failure_does_not_break_refresh(fake_db, monkeypatch):
    monkeypatch.setattr(fs, "fetch_one_yfinance", lambda symbol, exchange="NSE": dict(_INFO))

    class _Boom:
        def insert_one(self, doc):
            raise RuntimeError("boom")

    monkeypatch.setattr(
        db_client.Collections,
        "instruments_fundamentals_history",
        staticmethod(lambda: _Boom()),
    )
    # Must not raise; the latest-only upsert still lands.
    result = fs.refresh_one("INE000A01001", "TEST")
    assert result is not None
    assert fake_db["instruments_fundamentals"].count_documents({"isin": "INE000A01001"}) == 1
