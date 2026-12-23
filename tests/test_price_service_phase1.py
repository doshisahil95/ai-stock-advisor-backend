"""Phase 1 price-data regression tests (no network)."""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd

from app.services import price_service as ps


def test_df_to_rows_keeps_ohlc_with_nan_volume():
    idx = pd.DatetimeIndex([datetime(2026, 1, 1, tzinfo=timezone.utc)])
    df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [110.0],
            "Low": [90.0],
            "Close": [105.0],
            "Adj Close": [104.0],
            "Volume": [float("nan")],
        },
        index=idx,
    )
    rows = ps._df_to_rows(df, "AAA.NS", {"isin": "INE000A01001", "symbol": "AAA"})
    assert len(rows) == 1
    assert rows[0]["volume"] == 0
    assert float(rows[0]["adj_close"]) == 104.0


def test_df_to_rows_pd_na_volume_and_adj_close_become_safe_values():
    idx = pd.DatetimeIndex([datetime(2026, 1, 1, tzinfo=timezone.utc)])
    df = pd.DataFrame(
        {
            "Open": pd.array([100.0], dtype="Float64"),
            "High": pd.array([110.0], dtype="Float64"),
            "Low": pd.array([90.0], dtype="Float64"),
            "Close": pd.array([105.0], dtype="Float64"),
            "Adj Close": pd.array([pd.NA], dtype="Float64"),
            "Volume": pd.array([pd.NA], dtype="Int64"),
        },
        index=idx,
    )
    rows = ps._df_to_rows(df, "AAA.NS", {"isin": "INE000A01001", "symbol": "AAA"})
    assert len(rows) == 1
    assert rows[0]["volume"] == 0
    assert rows[0]["adj_close"] is None


def test_df_to_rows_nan_adj_close_becomes_none():
    idx = pd.DatetimeIndex([datetime(2026, 1, 1, tzinfo=timezone.utc)])
    df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [110.0],
            "Low": [90.0],
            "Close": [105.0],
            "Adj Close": [float("nan")],
            "Volume": [1000],
        },
        index=idx,
    )
    rows = ps._df_to_rows(df, "AAA.NS", {"isin": "INE000A01001", "symbol": "AAA"})
    assert len(rows) == 1
    assert rows[0]["adj_close"] is None


def test_batch_failure_retries_per_ticker(monkeypatch):
    idx = pd.DatetimeIndex([datetime(2026, 1, 1, tzinfo=timezone.utc)])

    def frame(close):
        return pd.DataFrame(
            {
                "Open": [close],
                "High": [close],
                "Low": [close],
                "Close": [close],
                "Adj Close": [close],
                "Volume": [100],
            },
            index=idx,
        )

    calls = []
    monkeypatch.setattr(ps.time, "sleep", lambda _: None)
    monkeypatch.setattr(ps, "_df_to_rows", lambda df, yt, meta: [{"symbol": meta["symbol"], "close": df.iloc[0]["Close"]}])

    def fake_download(*args, **kwargs):
        tickers = kwargs.get("tickers")
        calls.append(tickers)
        if " " in tickers:
            raise RuntimeError("batch failed")
        return frame(123)

    monkeypatch.setattr(ps.yf, "download", fake_download)
    rows = ps.fetch_eod_prices(
        [
            {"isin": "INE000A01001", "symbol": "AAA", "exchange": "NSE"},
            {"isin": "INE000A01002", "symbol": "BBB", "exchange": "NSE"},
        ]
    )
    assert calls == ["AAA.NS BBB.NS", "AAA.NS", "BBB.NS"]
    assert rows == [{"symbol": "AAA", "close": 123}, {"symbol": "BBB", "close": 123}]
