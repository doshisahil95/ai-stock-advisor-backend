"""Price service — fetch OHLCV from yfinance, store in `prices_daily`.

Two responsibilities:
  1. Bulk fetch from yfinance (handles batching, retries, BSE fallback)
  2. Read latest / historical prices from Mongo

The daily refresh script (scripts/refresh_prices.py) is the cron entry point.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable

from bson import Decimal128
import pandas as pd
import yfinance as yf
from pymongo import ASCENDING, DESCENDING, UpdateOne

from app.db.client import Collections
from app.models._common import _convert_decimals_to_decimal128, utcnow
from app.models.alert_log import Alert, TriggerData
from app.services.notify import push_public

log = logging.getLogger(__name__)

# ── Yahoo ticker conversion ──────────────────────────────────────────────────


def to_yahoo_ticker(symbol: str, exchange: str = "NSE") -> str:
    """NSE: INFY → INFY.NS  ;  BSE: PATELSAI → PATELSAI.BO"""
    suffix = ".BO" if exchange.upper() == "BSE" else ".NS"
    s = symbol.upper()
    return s if s.endswith(suffix) else f"{s}{suffix}"


# ── Fetch from yfinance ──────────────────────────────────────────────────────


def fetch_eod_prices(
    holdings_meta: list[dict],
    days_back: int = 7,
) -> list[dict]:
    """Fetch OHLCV for a list of (isin, symbol, exchange) over `days_back` days.

    Args:
        holdings_meta: list of dicts each with keys 'isin', 'symbol', 'exchange'
        days_back: how many calendar days of history to fetch (yfinance returns
                   only trading days within this window)

    Returns:
        list of price-doc dicts ready to upsert into `prices_daily`.
        On per-symbol failure, that symbol is skipped (logged) — partial success
        is fine; we'd rather have most prices than fail the whole batch.
    """
    if not holdings_meta:
        return []

    # yfinance accepts space-separated tickers; download in batches of ~50
    # to avoid rate-limit issues
    BATCH_SIZE = 50
    all_rows: list[dict] = []

    # Map yahoo_ticker → (isin, symbol, exchange) for re-association after fetch
    ticker_meta: dict[str, dict] = {}
    for h in holdings_meta:
        yt = to_yahoo_ticker(h["symbol"], h.get("exchange", "NSE"))
        ticker_meta[yt] = h

    end_date = datetime.now(
        timezone.utc
    ).date() + timedelta(  # tz-ok: .date() for yfinance date range, not stored
        days=1
    )  # yfinance is exclusive on end
    start_date = end_date - timedelta(days=days_back)

    def _download(tickers: list[str]):
        return yf.download(
            tickers=" ".join(tickers),
            start=start_date,
            end=end_date,
            auto_adjust=False,
            group_by="ticker",
            progress=False,
            threads=True,
        )

    tickers_list = list(ticker_meta.keys())
    log.info(
        "Fetching prices for %d tickers (%d days back)", len(tickers_list), days_back
    )

    for i in range(0, len(tickers_list), BATCH_SIZE):
        batch = tickers_list[i : i + BATCH_SIZE]
        log.info("  Batch %d: %d tickers", i // BATCH_SIZE + 1, len(batch))

        try:
            # auto_adjust=False: keep raw close + adj close separate.
            df = _download(batch)
        except Exception as exc:
            log.error("Batch fetch failed: %s — falling back to per-ticker", exc)
            df = None

        if df is None or df.empty:
            # One bad ticker can poison a batch. Retry each member independently
            # so the rest of the batch still lands.
            log.warning("Batch returned empty/failed — retrying per ticker")
            for yt in batch:
                try:
                    one = _download([yt])
                except Exception as exc:
                    log.error("Per-ticker fetch failed for %s: %s", yt, exc)
                    continue
                if one is None or one.empty:
                    log.warning("Ticker %s returned empty data", yt)
                    continue
                one_rows = _df_to_rows(one, yt, ticker_meta[yt])
                all_rows.extend(one_rows)
            continue

        # When only one ticker is in the batch, df has flat columns (no MultiIndex)
        # yfinance 1.3+ returns MultiIndex columns as (metric, ticker) regardless of group_by.
        # Normalize: if MultiIndex, swap to (ticker, metric) so we can do df[ticker].
        if hasattr(df.columns, "levels") and len(df.columns.levels) == 2:
            # If outer level looks like metrics ('Open','Close',...), swap.
            outer_values = set(df.columns.get_level_values(0))
            if outer_values & {"Open", "Close", "High", "Low", "Volume", "Adj Close"}:
                df = df.swaplevel(axis=1)
                df = df.sort_index(axis=1)

        if len(batch) == 1 and not hasattr(df.columns, "levels"):
            # Single-ticker, flat columns — direct
            yt = batch[0]
            rows = _df_to_rows(df, yt, ticker_meta[yt])
            all_rows.extend(rows)
        else:
            available_tickers = (
                set(df.columns.get_level_values(0))
                if hasattr(df.columns, "levels")
                else {batch[0]}
            )
            for yt in batch:
                if yt not in available_tickers:
                    log.warning("Ticker %s not returned by yfinance", yt)
                    continue
                ticker_df = df[yt].dropna(how="all")
                if ticker_df.empty:
                    log.warning("Ticker %s returned empty data", yt)
                    continue
                rows = _df_to_rows(ticker_df, yt, ticker_meta[yt])
                all_rows.extend(rows)

        # Be polite to yfinance
        if i + BATCH_SIZE < len(tickers_list):
            time.sleep(0.5)

    log.info("Fetched %d total OHLCV rows", len(all_rows))
    return all_rows


def _df_to_rows(ticker_df, yahoo_ticker: str, meta: dict) -> list[dict]:
    """Convert a yfinance OHLCV dataframe to our price-doc format."""
    rows = []
    for date_idx, row in ticker_df.iterrows():
        # Skip rows with all NaN (non-trading days, IPO pre-listing, etc.)
        if row.isna().all():
            continue
        try:
            open_p = row.get("Open")
            high = row.get("High")
            low = row.get("Low")
            close = row.get("Close")
            volume = row.get("Volume")
            adj_close = row.get("Adj Close")

            # Skip if any OHLC is missing/NaN.
            # F7 fix (Chat 5.5+): pre-fix this branch was dead — hasattr(p, "isnan")
            # is False for numpy scalars (the method is "isnan" not "isna"), AND
            # the second clause then called the wrong method name anyway. NaN
            # values flowed through to Decimal('NaN') and poisoned downstream P&L.
            # pd.isna handles None, NaN, NaT, pd.NA correctly.
            if any(p is None or pd.isna(p) for p in (open_p, high, low, close)):
                continue

            volume_value = 0 if volume is None or pd.isna(volume) else int(volume)
            adj_close_value = (
                None
                if adj_close is None or pd.isna(adj_close)
                else Decimal(str(round(float(adj_close), 4)))
            )

            # Cast pandas Timestamp -> UTC datetime
            ts = date_idx.to_pydatetime()
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            else:
                ts = ts.astimezone(timezone.utc)

            rows.append(
                {
                    "isin": meta["isin"],
                    "symbol": meta["symbol"],
                    "exchange": meta.get("exchange", "NSE"),
                    "date": ts.replace(hour=0, minute=0, second=0, microsecond=0),
                    "open": Decimal(str(round(float(open_p), 4))),
                    "high": Decimal(str(round(float(high), 4))),
                    "low": Decimal(str(round(float(low), 4))),
                    "close": Decimal(str(round(float(close), 4))),
                    "volume": volume_value,
                    "adj_close": adj_close_value,
                    "source": "yfinance",
                    "fetched_at": utcnow(),
                    "_schema_version": 1,
                }
            )
        except (TypeError, ValueError) as exc:
            log.debug("Skipping row %s for %s: %s", date_idx, yahoo_ticker, exc)
            continue
    return rows


# ── Upsert into Mongo ────────────────────────────────────────────────────────


def upsert_prices(rows: list[dict]) -> dict:
    """Bulk-upsert price rows into `prices_daily`. Returns counts."""
    if not rows:
        return {"upserted": 0, "modified": 0, "total": 0}

    coll = Collections.prices_daily()

    operations = [
        UpdateOne(
            {"isin": r["isin"], "date": r["date"]},
            {"$set": _convert_decimals_to_decimal128(r)},
            upsert=True,
        )
        for r in rows
    ]

    chunk_size = 1000
    upserted = modified = 0
    for i in range(0, len(operations), chunk_size):
        result = coll.bulk_write(operations[i : i + chunk_size], ordered=False)
        upserted += result.upserted_count
        modified += result.modified_count

    return {
        "upserted": upserted,
        "modified": modified,
        "total": coll.estimated_document_count(),
    }


# ── Read from Mongo ──────────────────────────────────────────────────────────


def get_latest_price(isin: str) -> dict | None:
    """Get the most recent price row for one ISIN."""
    return Collections.prices_daily().find_one(
        {"isin": isin},
        sort=[("date", DESCENDING)],
    )


def bulk_get_latest_prices(isins: list[str]) -> dict[str, dict]:
    """Get the most recent price row for each ISIN. Returns {isin: doc}.

    Preference order:
      1. Today's most recent intraday quote (from prices_intraday) — if available
      2. Most recent EOD bar (from prices_daily)

    Intraday docs are normalized into the same shape as EOD docs:
      - 'close' field is set to the intraday 'price' so callers don't care which source
      - 'date' is set to captured_at (so price_as_of stays meaningful)
    """
    if not isins:
        return {}

    intraday = bulk_get_latest_intraday(isins)

    # Always fetch EOD too — used as fallback and for ISINs with no intraday
    pipeline = [
        {"$match": {"isin": {"$in": isins}}},
        {"$sort": {"isin": 1, "date": -1}},
        {
            "$group": {
                "_id": "$isin",
                "latest": {"$first": "$$ROOT"},
            }
        },
    ]
    eod = {
        doc["_id"]: doc["latest"]
        for doc in Collections.prices_daily().aggregate(pipeline)
    }

    merged: dict[str, dict] = {}
    for isin in isins:
        if isin in intraday:
            i = intraday[isin]
            # Normalize to the shape annotate_with_current_price expects
            merged[isin] = {
                **i,
                "close": i["price"],
                "date": i["captured_at"],
            }
        elif isin in eod:
            merged[isin] = eod[isin]

    return merged


def get_price_history(isin: str, days: int = 30) -> list[dict]:
    """Get the last N trading days of OHLCV for one ISIN. Newest first."""
    cursor = (
        Collections.prices_daily()
        .find({"isin": isin})
        .sort("date", DESCENDING)
        .limit(days)
    )
    return list(cursor)


def bulk_get_previous_closes(
    isin_to_latest_date: dict[str, datetime],
) -> dict[str, Decimal | None]:
    """For each ISIN, get the close from the most recent trading day BEFORE
    that ISIN's latest_date.

    Returns {isin: previous_close_decimal_or_None}.
    Used to compute day gain — paired with bulk_get_latest_prices.

    P2-13 / master_todo #11: pushes the per-ISIN ``date < latest_date`` filter
    into Mongo via one indexed find_one per ISIN (the (isin, date) index makes
    each a single-doc point-query). The previous shape $push-ed every price doc
    for every ISIN into an in-memory array and filtered in Python, pulling ~34k
    docs per dashboard request. Delegates to the single-ISIN get_previous_close
    so the Decimal128/Decimal normalization lives in exactly one place.
    """
    if not isin_to_latest_date:
        return {}

    return {
        isin: get_previous_close(isin, latest_date)
        for isin, latest_date in isin_to_latest_date.items()
    }


def get_previous_close(isin: str, before_date: datetime) -> Decimal | None:
    """Get the close from the most recent trading day BEFORE `before_date`.

    Single-ISIN version of bulk_get_previous_closes. Use this for endpoints
    that work on one holding at a time.
    """
    doc = Collections.prices_daily().find_one(
        {"isin": isin, "date": {"$lt": before_date}},
        sort=[("date", -1)],
        projection={"close": 1, "_id": 0},
    )
    if not doc:
        return None
    v = doc["close"]
    if isinstance(v, Decimal128):
        return v.to_decimal()
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


def annotate_with_current_price(
    holding_doc: dict,
    latest_price_doc: dict | None,
    previous_close: Decimal | None = None,
) -> dict:
    """Compute live P&L fields and add them to a holding doc.

    Adds:
      - current_price (Decimal)
      - current_value (Decimal) = qty * current_price
      - unrealized_pnl (Decimal) = current_value - invested_amount
      - unrealized_pnl_pct (float) = unrealized_pnl / invested_amount * 100
      - day_gain (Decimal) = qty * (current_price - previous_close)
      - day_gain_pct (float) = (current_price / previous_close - 1) * 100
      - price_as_of (datetime) = the date of the latest price used
      - price_stale (bool) = true if latest price is more than 6 calendar days old

    If no price is available, sets all the above to None / 0.
    Day gain fields are only populated if `previous_close` is provided.
    """
    from datetime import datetime, timezone, timedelta

    def _to_dec(v):
        if isinstance(v, Decimal128):
            return v.to_decimal()
        if isinstance(v, Decimal):
            return v
        return Decimal(str(v))

    if not latest_price_doc:
        holding_doc["current_price"] = None
        holding_doc["current_value"] = None
        holding_doc["unrealized_pnl"] = None
        holding_doc["unrealized_pnl_pct"] = None
        holding_doc["day_gain"] = None
        holding_doc["day_gain_pct"] = None
        holding_doc["price_as_of"] = None
        holding_doc["price_stale"] = True
        return holding_doc

    qty = _to_dec(holding_doc["quantity"])
    invested = _to_dec(holding_doc["invested_amount"])
    current_price = _to_dec(latest_price_doc["close"])
    current_value = (qty * current_price).quantize(Decimal("0.01"))
    unrealized_pnl = (current_value - invested).quantize(Decimal("0.01"))
    pnl_pct = float((unrealized_pnl / invested) * 100) if invested > 0 else None

    # Day's gain (if we have yesterday's close)
    if previous_close is not None and previous_close > 0:
        prev_value = (qty * previous_close).quantize(Decimal("0.01"))
        day_gain = (current_value - prev_value).quantize(Decimal("0.01"))
        day_gain_pct = float(((current_price / previous_close) - 1) * 100)
    else:
        day_gain = None
        day_gain_pct = None

    price_date = latest_price_doc["date"]
    if price_date.tzinfo is None:
        price_date = price_date.replace(tzinfo=timezone.utc)
    # 6 calendar days (~4 NSE trading days across a weekend) is the canonical
    # threshold (P2-14 / master_todo #10: code is canonical, docstring aligned).
    is_stale = (datetime.now(timezone.utc) - price_date) > timedelta(
        days=6
    )  # tz-ok: aware staleness diff (price_date coerced aware above)

    holding_doc["current_price"] = current_price
    holding_doc["current_value"] = current_value
    holding_doc["unrealized_pnl"] = unrealized_pnl
    holding_doc["unrealized_pnl_pct"] = (
        round(pnl_pct, 2) if pnl_pct is not None else None
    )
    holding_doc["day_gain"] = day_gain
    holding_doc["day_gain_pct"] = (
        round(day_gain_pct, 2) if day_gain_pct is not None else None
    )
    holding_doc["price_as_of"] = price_date
    holding_doc["price_stale"] = is_stale

    return holding_doc


# ── Intraday fetch & storage ─────────────────────────────────────────────────


def fetch_intraday_quotes(holdings_meta: list[dict]) -> list[dict]:
    """Fetch the latest intraday quote per holding via yfinance 5-min bars.

    Args:
        holdings_meta: list of dicts each with keys 'isin', 'symbol', 'exchange'

    Returns:
        list of intraday-quote dicts ready for insert into prices_intraday.
        Empty list if market closed / yfinance returns nothing.
    """
    if not holdings_meta:
        return []

    BATCH_SIZE = 50
    all_rows: list[dict] = []
    now_utc = utcnow()

    ticker_meta: dict[str, dict] = {}
    for h in holdings_meta:
        yt = to_yahoo_ticker(h["symbol"], h.get("exchange", "NSE"))
        ticker_meta[yt] = h

    tickers_list = list(ticker_meta.keys())
    log.info("Intraday fetch: %d tickers (5m bars, period=1d)", len(tickers_list))

    for i in range(0, len(tickers_list), BATCH_SIZE):
        batch = tickers_list[i : i + BATCH_SIZE]
        try:
            df = yf.download(
                tickers=" ".join(batch),
                period="1d",
                interval="5m",
                auto_adjust=False,
                group_by="ticker",
                progress=False,
                threads=True,
            )
        except Exception as exc:
            log.error("Intraday batch fetch failed: %s", exc)
            continue

        if df is None or df.empty:
            log.warning("Intraday batch returned empty df — market closed?")
            continue

        # Same column normalization as fetch_eod_prices
        if hasattr(df.columns, "levels") and len(df.columns.levels) == 2:
            outer_values = set(df.columns.get_level_values(0))
            if outer_values & {"Open", "Close", "High", "Low", "Volume", "Adj Close"}:
                df = df.swaplevel(axis=1)
                df = df.sort_index(axis=1)

        # Per-ticker extraction
        if len(batch) == 1 and not hasattr(df.columns, "levels"):
            yt = batch[0]
            row = _intraday_row_from_df(df, yt, ticker_meta[yt], now_utc)
            if row:
                all_rows.append(row)
        else:
            available_tickers = (
                set(df.columns.get_level_values(0))
                if hasattr(df.columns, "levels")
                else {batch[0]}
            )
            for yt in batch:
                if yt not in available_tickers:
                    continue
                ticker_df = df[yt].dropna(how="all")
                if ticker_df.empty:
                    continue
                row = _intraday_row_from_df(ticker_df, yt, ticker_meta[yt], now_utc)
                if row:
                    all_rows.append(row)

        if i + BATCH_SIZE < len(tickers_list):
            time.sleep(0.3)

    log.info("Intraday fetch: got %d quotes", len(all_rows))
    return all_rows


# ── IST helpers (P1-4 / master_todo #9) ──────────────────────────────────────
IST = timezone(timedelta(hours=5, minutes=30))  # fixed UTC+5:30; India has no DST


def _to_ist(ts) -> datetime:
    """Convert a datetime / pandas Timestamp to IST.

    tz-aware inputs are converted; tz-naive inputs are treated as UTC first,
    matching the naive->UTC convention used elsewhere in this module
    (see _df_to_rows and annotate_with_current_price).
    """
    if hasattr(ts, "to_pydatetime"):
        ts = ts.to_pydatetime()
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(IST)


def _intraday_row_from_df(
    ticker_df, yahoo_ticker: str, meta: dict, captured_at: datetime
) -> dict | None:
    """Reduce an intraday OHLCV DF into a single 'latest quote' row.

    F8 fix (Chat 5.5+): pre-fix only dropped NaN on Close, so Open/High/Low
    could still be NaN on a partial 5m bar and flow through to Decimal('NaN'),
    poisoning every downstream live P&L during market hours. We now drop NaN
    across OHL+Close, and guard Volume sum against NaN since pandas .sum()
    returns NaN when all values are NaN (then `NaN or 0` evaluates to NaN
    because NaN is truthy in Python, breaking int() conversion).
    """
    try:
        clean = ticker_df.dropna(subset=["Open", "High", "Low", "Close"])
        if clean.empty:
            return None
        last = clean.iloc[-1]
        # P1-4 / master_todo #9 (holiday guard): yfinance period="1d" can
        # return the prior trading day's bars on an NSE holiday (a stale bar).
        # If the latest bar's IST date != today's IST date, treat it as "no
        # quote" so a holiday-stale row never lands in prices_intraday (and
        # never becomes a bogus "current price" via bulk_get_latest_intraday).
        bar_ist_date = _to_ist(clean.index[-1]).date()
        today_ist_date = _to_ist(captured_at).date()
        if bar_ist_date != today_ist_date:
            log.info(
                "Intraday bar for %s dated %s IST != today %s IST - stale "
                "(market holiday?); skipping",
                yahoo_ticker,
                bar_ist_date,
                today_ist_date,
            )
            return None

        # pandas .max()/.min() ignore NaN by default (skipna=True), but
        # return NaN if EVERY value is NaN — defensive check.
        high_max = clean["High"].max()
        low_min = clean["Low"].min()
        vol_sum = clean["Volume"].sum()
        if pd.isna(high_max) or pd.isna(low_min):
            return None
        return {
            "isin": meta["isin"],
            "symbol": meta["symbol"],
            "exchange": meta.get("exchange", "NSE"),
            "captured_at": captured_at,
            "price": Decimal(str(round(float(last["Close"]), 4))),
            "open_today": Decimal(str(round(float(clean.iloc[0]["Open"]), 4))),
            "day_high": Decimal(str(round(float(high_max), 4))),
            "day_low": Decimal(str(round(float(low_min), 4))),
            "volume_today": int(vol_sum) if not pd.isna(vol_sum) else 0,
            "source": "yfinance_intraday",
            "_schema_version": 1,
        }
    except Exception as exc:
        log.warning("Skipping intraday row for %s: %s", yahoo_ticker, exc)
        return None


def insert_intraday_quotes(rows: list[dict]) -> int:
    """Insert (not upsert) intraday quotes — each cron run is its own snapshot.

    Returns count inserted.
    """
    if not rows:
        return 0
    docs = [_convert_decimals_to_decimal128(r) for r in rows]
    Collections.prices_intraday().insert_many(docs, ordered=False)
    return len(docs)


def bulk_get_latest_intraday(isins: list[str]) -> dict[str, dict]:
    """For each ISIN, return the most recent intraday quote captured TODAY (IST).

    Returns {} for ISINs without an intraday quote today (e.g. weekends, off hours).

    #80 L7: "today" is bounded in IST (the market's timezone), matching the rest
    of the intraday path (see _to_ist staleness checks), not UTC. utcnow() is
    naive-UTC and captured_at is stored naive-UTC, so we take IST-midnight and
    convert back to a naive-UTC instant for the compare. During market hours
    (09:15-15:30 IST) this selects the same rows as the old UTC-midnight bound;
    it only removes the latent 00:00-05:30 IST off-hours ambiguity.
    """
    if not isins:
        return {}

    now_ist = utcnow().replace(tzinfo=timezone.utc).astimezone(IST)
    ist_midnight = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start = ist_midnight.astimezone(timezone.utc).replace(tzinfo=None)

    pipeline = [
        {
            "$match": {
                "isin": {"$in": isins},
                "captured_at": {"$gte": today_start},
            }
        },
        {"$sort": {"isin": 1, "captured_at": -1}},
        {
            "$group": {
                "_id": "$isin",
                "doc": {"$first": "$$ROOT"},
            }
        },
    ]

    return {
        r["_id"]: r["doc"] for r in Collections.prices_intraday().aggregate(pipeline)
    }


#  Stop-loss intraday alerts (master_todo #41 / TD6)

# #73 U2-c: bound the Guard-B "was this stop/target ever armed?" probe to a
# recent window. prices_intraday has a 90-day TTL, so an unbounded all-time
# scan (a) lets a single ancient tick permanently arm a garbage stop/target and
# (b) silently changes arm state as old ticks age out. 30 days is a stable
# "recently crossed through" horizon comfortably inside the TTL.
_ARM_WINDOW_DAYS = 30


def _ARM_WINDOW_FLOOR() -> datetime:
    return utcnow() - timedelta(days=_ARM_WINDOW_DAYS)


def evaluate_stop_loss_alerts(rows: list[dict]) -> int:
    """Fire a rising-edge stop-loss alert per holding whose latest intraday
    price has just crossed BELOW its configured stop_loss.

    Called by scripts/refresh_prices_intraday.py right after
    insert_intraday_quotes, on the SAME rows already fetched -- there is NO
    parallel price fetch here; the cron stays a thin caller.

    Behaviour:
      - Only holdings with stop_loss set AND "stop_loss" in alert_on are checked.
      - Rising edge: fire once when price crosses below stop_loss, stay quiet
        while it remains below, and re-arm when a later intraday tick shows
        price back at/above stop_loss.
      - Dedup is success-gated: only a previously DELIVERED stop_loss_hit alert
        (delivery_status == "sent") suppresses re-fires. A prior send that FAILED
        does not suppress, so a transient ntfy outage can't silently swallow a
        real breach -- the next 15-min tick retries.
      - Transport is ntfy-only via push_public("price", ...) (a daily email would
        be noise; mirrors #25 auto-drift). Every attempt is persisted to
        alerts_log as the durable audit row, whether the push succeeded or not.

    Returns the number of alerts fired (attempted) this run.
    """
    if not rows:
        return 0

    # isin -> latest intraday price (Decimal; rows are pre-Decimal128).
    price_by_isin: dict[str, Decimal] = {}
    for r in rows:
        p = r.get("price")
        if p is None:
            continue
        price_by_isin[r["isin"]] = p if isinstance(p, Decimal) else Decimal(str(p))

    if not price_by_isin:
        return 0

    isins = list(price_by_isin.keys())
    holdings = list(
        Collections.holdings().find(
            {
                "deleted_at": None,
                "isin": {"$in": isins},
                "stop_loss": {"$ne": None},
                "alert_on": "stop_loss",  # array-membership match
            },
            {"isin": 1, "symbol": 1, "stop_loss": 1, "avg_cost": 1, "quantity": 1},
        )
    )
    if not holdings:
        return 0

    alerts_log = Collections.alerts_log()
    intraday = Collections.prices_intraday()
    fired = 0

    def _to_dec(v) -> Decimal:
        if isinstance(v, Decimal128):
            return v.to_decimal()
        if isinstance(v, Decimal):
            return v
        return Decimal(str(v))

    for h in holdings:
        isin = h["isin"]
        symbol = h.get("symbol", isin)
        ltp = price_by_isin.get(isin)
        if ltp is None:
            continue
        stop_loss = _to_dec(h["stop_loss"])

        # Only a strictly-below tick is a breach.
        if ltp >= stop_loss:
            continue

        # Success-gated rising-edge dedup: most recent DELIVERED stop_loss_hit
        # alert for this ISIN. If one exists, stay quiet unless a later intraday
        # tick has since re-armed (price back at/above stop_loss).
        last_sent = alerts_log.find_one(
            {
                "isin": isin,
                "alert_type": "stop_loss_hit",
                "delivery_status": "sent",
            },
            sort=[("sent_at", DESCENDING)],
        )
        if last_sent is not None:
            rearmed = (
                intraday.find_one(
                    {
                        "isin": isin,
                        "captured_at": {"$gt": last_sent["sent_at"]},
                        "price": {"$gte": Decimal128(stop_loss)},
                    }
                )
                is not None
            )
            if not rearmed:
                continue  # still below since the last delivered alert -- suppress
        else:
            # #67 (User review): a first-ever fire must PROVE the stop was armed
            # -- some intraday tick for this ISIN was at/above stop_loss at some
            # point, i.e. the price genuinely crossed DOWN through the stop. A
            # stop_loss set at/above every price the stock has ever traded at
            # (test/seed pollution like GAEL 1000 or OLAELEC 212312) was never
            # armed and would otherwise fire on the very first tick. Suppress it.
            # #73 U2-c: bound the arm probe to a recent window. An unbounded
            # all-time scan lets a single ancient tick permanently "arm" a
            # garbage stop, and because prices_intraday has a 90-day TTL the
            # arm state would silently change as old ticks age out. A bounded
            # window makes "recently crossed through" deterministic.
            armed = (
                intraday.find_one(
                    {
                        "isin": isin,
                        "captured_at": {"$gte": _ARM_WINDOW_FLOOR()},
                        "price": {"$gte": Decimal128(stop_loss)},
                    }
                )
                is not None
            )
            if not armed:
                continue  # stop_loss >= every observed price -- never armed

        # Rising edge (or re-armed): fire.
        ltp_str = f"{ltp:.2f}"
        sl_str = f"{stop_loss:.2f}"
        title = f"{symbol} stop-loss hit"
        body = f"{symbol} \u20b9{ltp_str} crossed below stop-loss \u20b9{sl_str}"

        pct_change = float((ltp / stop_loss - 1) * 100) if stop_loss > 0 else None

        # #73 U2-a: BUILD the Alert (and its TriggerData) BEFORE the push, so any
        # model-validation error surfaces before we send — a post-push
        # validation/insert failure would leave a delivered push with no
        # delivery_status:"sent" audit row, and the success-gated dedup would
        # re-fire the SAME push every 15-min tick (duplicate real pushes).
        def _mk_alert(delivery_status: str, delivery_error: str, ntfy_message_id: str):
            return Alert(
                alert_type="stop_loss_hit",
                severity="high",
                channel="ntfy_public_price",
                isin=isin,
                symbol=symbol,
                title=title,
                body=body,
                trigger_data=TriggerData(
                    current_price=ltp,
                    stop_loss=stop_loss,
                    avg_cost=_to_dec(h["avg_cost"])
                    if h.get("avg_cost") is not None
                    else None,
                    quantity=_to_dec(h["quantity"])
                    if h.get("quantity") is not None
                    else None,
                    pct_change=pct_change,
                ),
                ntfy_message_id=ntfy_message_id,
                delivery_status=delivery_status,
                delivery_error=delivery_error,
            )

        # Validate the Alert shape now (raises here, before any push).
        _mk_alert("sent", "", "")

        delivery_status = "sent"
        delivery_error = ""
        ntfy_message_id = ""
        try:
            resp = push_public(
                channel="price",
                title=title,
                message=body,
                priority="high",
                tags=["rotating_light"],
            )
            if isinstance(resp, dict):
                ntfy_message_id = str(resp.get("id", "") or "")
        except Exception as exc:  # push_public raises on transport failure
            log.exception("Stop-loss ntfy push failed for %s", isin)
            delivery_status = "failed"
            delivery_error = str(exc)

        try:
            alerts_log.insert_one(
                _mk_alert(delivery_status, delivery_error, ntfy_message_id).to_mongo()
            )
        except Exception:
            # A rare post-push insert failure means dedup may re-fire next tick
            # (a duplicate push) rather than silently swallow a real breach —
            # the safe direction. Log loudly.
            log.exception(
                "Stop-loss audit insert failed for %s after delivery_status=%s",
                isin,
                delivery_status,
            )
        fired += 1

    return fired


#  Target-price intraday alerts (master_todo #56)


def evaluate_target_price_alerts(rows: list[dict]) -> int:
    """Fire a rising-edge target-price alert per holding whose latest intraday
    price has just crossed ABOVE its configured target_price.

    Direct mirror of evaluate_stop_loss_alerts (#41) on the SAME intraday write
    path -- called by scripts/refresh_prices_intraday.py right after
    insert_intraday_quotes on the SAME rows already fetched (NO parallel price
    fetch; the cron stays a thin caller). Every axis is the stop-loss logic
    inverted:

      - Only holdings with target_price set AND "target" in alert_on are checked
        (the Holding model default alert_on is ["stop_loss", "target", ...], so
        the token is "target", not "target_price").
      - Rising edge: fire once when price crosses ABOVE target_price, stay quiet
        while it remains above, and re-arm when a later intraday tick shows
        price back at/below target_price.
      - Dedup is success-gated: only a previously DELIVERED target_hit alert
        (delivery_status == "sent") suppresses re-fires. A prior send that
        FAILED does not suppress, so a transient ntfy outage can't silently
        swallow a real breach -- the next 15-min tick retries.
      - #67 Guard B analog: a first-ever fire must PROVE the target was armed --
        some intraday tick for this ISIN was at/below target_price at some point,
        i.e. the price genuinely crossed UP through the target. A target_price
        set at/below every price the stock has ever traded at (garbage/seed
        pollution) was never armed and would otherwise fire on the very first
        tick. Suppress it.
      - Transport is ntfy-only via push_public("price", ...); every attempt is
        persisted to alerts_log as the durable audit row (Alert
        alert_type="target_hit"), whether the push succeeded or not.

    Returns the number of alerts fired (attempted) this run.
    """
    if not rows:
        return 0

    # isin -> latest intraday price (Decimal; rows are pre-Decimal128).
    price_by_isin: dict[str, Decimal] = {}
    for r in rows:
        p = r.get("price")
        if p is None:
            continue
        price_by_isin[r["isin"]] = p if isinstance(p, Decimal) else Decimal(str(p))

    if not price_by_isin:
        return 0

    isins = list(price_by_isin.keys())
    holdings = list(
        Collections.holdings().find(
            {
                "deleted_at": None,
                "isin": {"$in": isins},
                "target_price": {"$ne": None},
                "alert_on": "target",  # array-membership match
            },
            {"isin": 1, "symbol": 1, "target_price": 1, "avg_cost": 1, "quantity": 1},
        )
    )
    if not holdings:
        return 0

    alerts_log = Collections.alerts_log()
    intraday = Collections.prices_intraday()
    fired = 0

    def _to_dec(v) -> Decimal:
        if isinstance(v, Decimal128):
            return v.to_decimal()
        if isinstance(v, Decimal):
            return v
        return Decimal(str(v))

    for h in holdings:
        isin = h["isin"]
        symbol = h.get("symbol", isin)
        ltp = price_by_isin.get(isin)
        if ltp is None:
            continue
        target_price = _to_dec(h["target_price"])

        # Only a strictly-above tick is a target breach.
        if ltp <= target_price:
            continue

        # Success-gated rising-edge dedup: most recent DELIVERED target_hit
        # alert for this ISIN. If one exists, stay quiet unless a later intraday
        # tick has since re-armed (price back at/below target_price).
        last_sent = alerts_log.find_one(
            {
                "isin": isin,
                "alert_type": "target_hit",
                "delivery_status": "sent",
            },
            sort=[("sent_at", DESCENDING)],
        )
        if last_sent is not None:
            rearmed = (
                intraday.find_one(
                    {
                        "isin": isin,
                        "captured_at": {"$gt": last_sent["sent_at"]},
                        "price": {"$lte": Decimal128(target_price)},
                    }
                )
                is not None
            )
            if not rearmed:
                continue  # still above since the last delivered alert -- suppress
        else:
            # #67 Guard B analog: a first-ever fire must PROVE the target was
            # armed -- some intraday tick for this ISIN was at/below target_price
            # at some point, i.e. the price genuinely crossed UP through the
            # target. A target_price set at/below every price the stock has ever
            # traded at (garbage/seed pollution) was never armed and would
            # otherwise fire on the very first tick. Suppress it.
            # #73 U2-c: bounded to a recent window (see _ARM_WINDOW_FLOOR).
            armed = (
                intraday.find_one(
                    {
                        "isin": isin,
                        "captured_at": {"$gte": _ARM_WINDOW_FLOOR()},
                        "price": {"$lte": Decimal128(target_price)},
                    }
                )
                is not None
            )
            if not armed:
                continue  # target_price <= every observed price -- never armed

        # Rising edge (or re-armed): fire.
        ltp_str = f"{ltp:.2f}"
        tp_str = f"{target_price:.2f}"
        title = f"{symbol} target hit"
        body = f"{symbol} \u20b9{ltp_str} crossed above target \u20b9{tp_str}"

        pct_change = (
            float((ltp / target_price - 1) * 100) if target_price > 0 else None
        )

        # #73 U2-a: build + validate the Alert BEFORE the push (see the
        # stop-loss evaluator for the rationale).
        def _mk_alert(delivery_status: str, delivery_error: str, ntfy_message_id: str):
            return Alert(
                alert_type="target_hit",
                severity="high",
                channel="ntfy_public_price",
                isin=isin,
                symbol=symbol,
                title=title,
                body=body,
                trigger_data=TriggerData(
                    current_price=ltp,
                    target_price=target_price,
                    avg_cost=_to_dec(h["avg_cost"])
                    if h.get("avg_cost") is not None
                    else None,
                    quantity=_to_dec(h["quantity"])
                    if h.get("quantity") is not None
                    else None,
                    pct_change=pct_change,
                ),
                ntfy_message_id=ntfy_message_id,
                delivery_status=delivery_status,
                delivery_error=delivery_error,
            )

        _mk_alert("sent", "", "")  # validate before any push

        delivery_status = "sent"
        delivery_error = ""
        ntfy_message_id = ""
        try:
            resp = push_public(
                channel="price",
                title=title,
                message=body,
                priority="high",
                tags=["dart"],
            )
            if isinstance(resp, dict):
                ntfy_message_id = str(resp.get("id", "") or "")
        except Exception as exc:  # push_public raises on transport failure
            log.exception("Target-price ntfy push failed for %s", isin)
            delivery_status = "failed"
            delivery_error = str(exc)

        try:
            alerts_log.insert_one(
                _mk_alert(delivery_status, delivery_error, ntfy_message_id).to_mongo()
            )
        except Exception:
            log.exception(
                "Target-price audit insert failed for %s after delivery_status=%s",
                isin,
                delivery_status,
            )
        fired += 1

    return fired


def compute_ew_benchmark_return(
    isins: list[str],
    from_date: datetime,
    to_date: datetime,
    cache: dict | None = None,
) -> float | None:
    """Equal-weighted NIFTY 100 return between two dates (percent).

    The SINGLE implementation of the EW-NIFTY return (Phase 14.2, #99). It
    lives here, next to the price data, and is imported by:
      * outcome_tracker._compute_nifty100_ew_return (forward scoring), and
      * suggestion_engine (relative-strength signals).

    Uses adjusted closes (raw-close fallback) so the forward benchmark has the
    same corporate-action basis as the relative-strength signal. Existing
    `nifty_at_*` values already stored on historical outcomes are NOT
    rewritten; only new calculations use this basis.

    `cache` is a per-call dict keyed by (from_date, to_date). Every candidate
    from one run shares `suggested_at` (and therefore the target dates), so
    this collapses the per-outcome recompute from O(candidates) to O(1) per
    (run, window). The cache is per-call (no module global), so there is no
    cross-run/test leakage; `isins` is constant within a call so keying on the
    dates alone is correct.
    """
    key = (from_date, to_date)
    if cache is not None and key in cache:
        return cache[key]
    returns: list[float] = []
    for isin in isins:
        history_from = list(
            Collections.prices_daily()
            .find(
                {"isin": isin, "date": {"$lte": from_date}},
                {"close": 1, "adj_close": 1, "date": 1},
            )
            .sort("date", -1)
            .limit(1)
        )
        history_to = list(
            Collections.prices_daily()
            .find(
                {"isin": isin, "date": {"$lte": to_date}},
                {"close": 1, "adj_close": 1, "date": 1},
            )
            .sort("date", -1)
            .limit(1)
        )
        if not history_from or not history_to:
            continue
        p_from = _signal_price(history_from[0])
        p_to = _signal_price(history_to[0])
        if p_from is None or p_to is None or p_from <= 0:
            continue
        returns.append((p_to / p_from - 1) * 100)
    result = sum(returns) / len(returns) if returns else None
    if cache is not None:
        cache[key] = result
    return result


def _flt_price(value) -> float | None:
    """Coerce a Mongo price (Decimal128 / Decimal / float) to float."""
    if value is None:
        return None
    if isinstance(value, Decimal128):
        value = value.to_decimal()
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and abs(out) != float("inf") else None


def _signal_price(value) -> float | None:
    """Adjusted close for signal math, with raw-close fallback."""
    adj = _flt_price(value.get("adj_close"))
    return adj if adj is not None else _flt_price(value.get("close"))


def compute_ew_return_from_histories(
    price_history_by_isin: dict,
    isins: list[str],
    lookback_days: int,
) -> float | None:
    """Equal-weighted return over `lookback_days` from already-loaded histories.

    Phase 14.2 (#99): snapshot-side counterpart of
    `compute_ew_benchmark_return` (which reads point-in-time closes from Mongo).
    Both return an equal-weighted percent return; this one reuses the price
    histories the suggestion snapshot already fetched, so relative-strength
    signals add no extra DB reads. Histories are newest-first, matching
    `get_price_history`.
    """
    returns: list[float] = []
    for isin in isins:
        history = price_history_by_isin.get(isin) or []
        if len(history) <= lookback_days:
            continue
        latest = _signal_price(history[0])
        old = _signal_price(history[lookback_days])
        if latest is None or old is None or old <= 0:
            continue
        returns.append((latest / old - 1) * 100)
    return sum(returns) / len(returns) if returns else None
