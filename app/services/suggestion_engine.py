"""Suggestion engine — orchestrates one full weekly run (Unit 3).

F2 (chunk 5): adds a sell-side pipeline behind the same run_suggestions
entry point, switched by direction. Buy-side is unchanged except that
it now activates the F14 earnings-proximity gate by passing
next_earnings_by_isin to score_candidates.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from decimal import Decimal

from bson import Decimal128

from app.db.client import Collections
from app.models._common import utcnow
from app.models.suggestion import SuggestionDirection, SuggestionRun
from app.services.digest_delivery import send_weekly_digest
from app.services.dossier_service import generate_dossiers_for_top_k
from app.services.fundamentals_service import (
    DEFAULT_FRESHNESS_DAYS,
    get_latest_bulk as get_fundamentals_bulk,
    get_next_earnings_bulk,
    is_fresh as is_fundamentals_fresh,
)
from app.services.news_signals import compute_news_signals_bulk
from app.services.outcome_tracker import create_outcomes_for_run
from app.services.price_service import (
    bulk_get_latest_prices,
    get_price_history,
)
from app.services.scoring_service import (
    DEFAULT_CONFIG,
    DEFAULT_SELL_CONFIG,
    compute_signal_health,
    current_git_sha,
    score_candidates,
    score_sell_candidates,
)
from app.services.variant_service import load_champion_config

log = logging.getLogger(__name__)

PRICE_HISTORY_DAYS = 252


# ─────────────────────────────────────────────────────────────────────
# Universe builders
# ─────────────────────────────────────────────────────────────────────


def build_universe() -> list[dict]:
    """Buy-side universe: NIFTY 100 instruments UNION watchlist (F13).

    NIFTY 100 instruments plus any ISIN the user has explicitly watchlisted
    (monitored_stocks status=="watchlist"). Watchlist names are typically
    outside NIFTY 100, so the ones not already present are resolved from the
    instruments collection by ISIN and merged in, deduped by ISIN.

    Held names are NOT added here -- they're filtered downstream by
    filter_universe exactly as before, so a held ISIN that is also
    watchlisted stays out of the buy candidate set. Watchlist membership is
    never excluded by get_excluded_isins (it only scans rejected/tracking),
    so watchlisting a previously-rejected ISIN un-suppresses it.

    Returns dicts of {isin, symbol, exchange, name}.
    """
    proj = {"_id": 0, "isin": 1, "symbol": 1, "exchange": 1, "name": 1}
    by_isin: dict[str, dict] = {
        inst["isin"]: inst
        for inst in Collections.instruments().find({"in_nifty100": True}, proj)
    }
    watchlist_isins = get_watchlist_isins()
    missing = watchlist_isins - by_isin.keys()
    if missing:
        found = 0
        for inst in Collections.instruments().find(
            {"isin": {"$in": list(missing)}}, proj
        ):
            by_isin[inst["isin"]] = inst
            found += 1
        not_in_instruments = len(missing) - found
        if not_in_instruments:
            log.warning(
                "build_universe: %d watchlist ISIN(s) not found in instruments "
                "(no price/fundamentals available, skipped)",
                not_in_instruments,
            )
    return list(by_isin.values())


def get_watchlist_isins() -> set[str]:
    """All ISINs the user has explicitly watchlisted (F13).

    monitored_stocks rows with status=="watchlist". Force-added to the
    buy-side universe by build_universe and to the data-refresh universe by
    the fundamentals + news cron scripts (the F13 data-volume multiplier).
    """
    cursor = Collections.monitored_stocks().find(
        {"status": "watchlist"},
        {"_id": 0, "isin": 1},
    )
    return {d["isin"] for d in cursor if d.get("isin")}


def get_held_isins() -> set[str]:
    """All ISINs currently held (active holdings only)."""
    cursor = Collections.holdings().find(
        {"deleted_at": None},
        {"_id": 0, "isin": 1},
    )
    return {d["isin"] for d in cursor}


def get_active_holdings_full() -> list[dict]:
    """Sell-side universe: full active holding docs.

    Used to build the candidate list AND to compute portfolio_value
    and feed extract_sell_signals. Returns full docs (not just isin).
    """
    cursor = Collections.holdings().find(
        {"deleted_at": None},
        {
            "_id": 0,
            "isin": 1,
            "symbol": 1,
            "exchange": 1,
            "name": 1,
            "quantity": 1,
            "avg_cost": 1,
            "invested_amount": 1,
            "first_purchased_at": 1,
            "target_price": 1,
            "stop_loss": 1,
        },
    )
    return list(cursor)


# F5b: acted-but-not-held soft-exclude window. Closes the loop where the
# user clicks "Acted" but the position doesn't end up in holdings (sold
# quickly, broker reconcile lag, didn't actually place the trade). After
# 30 days the held filter takes over if the trade landed; otherwise the
# candidate resurfaces — which is the right behavior either way.
ACTED_EXCLUDE_WINDOW_DAYS = 30
REJECTED_EXCLUDE_WINDOW_DAYS = 90


def _to_aware_utc(dt):
    """Normalize a Mongo-fetched datetime to tz-aware UTC for comparison."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_excluded_isins(
    now: datetime | None = None,
    rejection_window_days: int = REJECTED_EXCLUDE_WINDOW_DAYS,
    acted_window_days: int = ACTED_EXCLUDE_WINDOW_DAYS,
    direction: SuggestionDirection = "buy",
) -> dict[str, set[str]]:
    """Return ISINs to exclude from build_universe, split by bucket.

    Renamed and broadened from get_rejected_isins (Chat 3 / F6 / F5b).
    Buckets:
      - "rejected": status=="rejected" AND rejected_at >= now - 90d
      - "acted":    status=="tracking" AND acted_at    >= now - 30d  (F5b)

    "passed" is NOT included. Per PROJECT_STATE 13 F6 / 20.7, a "passed"
    action is a per-run UI hint (the API enrichment path stamps user_action
    so the card collapses on the current view); the next scheduled run gets
    a fresh look because market conditions change. See enrich_run for the
    user_action gating logic.

    TD1/#43 (direction-scoped exclusion): monitored_stocks stays ONE doc per
    ISIN (no dual rows), but the feedback writer now stamps `feedback_direction`
    ("buy"/"sell") on the doc. This function excludes an ISIN only when its
    `feedback_direction` matches the requested `direction`, so a user rejecting
    a SELL suggestion for INFY no longer also suppresses the next BUY suggestion
    for INFY (and vice versa) — the leak previously documented here.

    BACK-COMPAT: docs written before #43 (and the two live pre-#43 docs) have
    no `feedback_direction`. A missing/None value is treated as matching the
    requested direction, so exclusion behavior for those docs is BYTE-IDENTICAL
    to the prior direction-agnostic behavior until direction-tagged feedback is
    written. The buy pipeline passes direction="buy", the sell pipeline "sell".
    """
    if now is None:
        now = datetime.now(
            timezone.utc
        )  # tz-ok: in-memory; coerced aware and compared below, not persisted
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    rejected_cutoff = now - timedelta(days=rejection_window_days)
    acted_cutoff = now - timedelta(days=acted_window_days)

    # Single scan; route into per-bucket sets in Python. Universe of
    # ever-feedback'd ISINs is tiny (single-user, low frequency). The Mongo
    # query intentionally includes docs whose shared status is "passed" —
    # per-direction maps may still hold an earlier rejected/acted state that
    # must remain authoritative for its own direction.
    cursor = Collections.monitored_stocks().find(
        {},
        {
            "_id": 0,
            "isin": 1,
            "status": 1,
            "rejected_at": 1,
            "acted_at": 1,
            "feedback_direction": 1,
            "feedback_by_direction": 1,
            "acted_at_by_direction": 1,
            "rejected_at_by_direction": 1,
        },
    )

    rejected: set[str] = set()
    acted: set[str] = set()
    for doc in cursor:
        isin = doc.get("isin")
        if not isin:
            continue
        # A watchlist row is not feedback state, even if it previously carried
        # feedback before being (re)added to the watchlist.
        if doc.get("status") == "watchlist":
            continue

        by_dir = doc.get("feedback_by_direction") or {}
        if direction in by_dir:
            action = by_dir.get(direction)
            if action == "rejected":
                ts = _to_aware_utc(
                    (doc.get("rejected_at_by_direction") or {}).get(direction)
                )
                if ts and ts >= rejected_cutoff:
                    rejected.add(isin)
            elif action == "acted":
                ts = _to_aware_utc(
                    (doc.get("acted_at_by_direction") or {}).get(direction)
                )
                if ts and ts >= acted_cutoff:
                    acted.add(isin)
            continue

        # Legacy fallback: pre-per-direction docs. A missing direction matches
        # any side, preserving pre-#43 behavior.
        fb_dir = doc.get("feedback_direction")
        if fb_dir is not None and fb_dir != direction:
            continue
        status_val = doc.get("status")
        if status_val == "rejected":
            rejected_at = _to_aware_utc(doc.get("rejected_at"))
            if rejected_at and rejected_at >= rejected_cutoff:
                rejected.add(isin)
        elif status_val == "tracking":
            acted_at = _to_aware_utc(doc.get("acted_at"))
            if acted_at and acted_at >= acted_cutoff:
                acted.add(isin)

    return {"rejected": rejected, "acted": acted}


def filter_universe(
    universe: list[dict],
    held: set[str],
    excluded: dict[str, set[str]],
) -> tuple[list[dict], dict[str, int]]:
    """Filter universe by held + per-bucket excluded sets.

    Buy-side helper. Sell-side has a separate filter (sell universe is
    HELD by construction, so no held filter; only excluded buckets).

    Returns the filtered list and a counter dict with keys:
    held, rejected, acted.
    """
    filtered: list[dict] = []
    counts = {"held": 0, "rejected": 0, "acted": 0}
    rejected = excluded.get("rejected", set())
    acted = excluded.get("acted", set())
    for inst in universe:
        isin = inst["isin"]
        if isin in held:
            counts["held"] += 1
            continue
        if isin in rejected:
            counts["rejected"] += 1
            continue
        if isin in acted:
            counts["acted"] += 1
            continue
        filtered.append(inst)
    return filtered, counts


def filter_sell_universe(
    holdings: list[dict],
    excluded: dict[str, set[str]],
) -> tuple[list[dict], dict[str, int]]:
    """Filter sell-side universe (active holdings) by excluded buckets.

    Sell-side does NOT exclude by 'held' (held IS the universe).
    Still applies the F6 'rejected' and F5b 'acted' filters: if the user
    rejected a sell suggestion for INFY 5 days ago, don't surface it
    again next Sunday.
    """
    filtered: list[dict] = []
    counts = {"rejected": 0, "acted": 0}
    rejected = excluded.get("rejected", set())
    acted = excluded.get("acted", set())
    for h in holdings:
        isin = h["isin"]
        if isin in rejected:
            counts["rejected"] += 1
            continue
        if isin in acted:
            counts["acted"] += 1
            continue
        filtered.append(h)
    return filtered, counts


# ─────────────────────────────────────────────────────────────────────
# Data freshness + price history
# ─────────────────────────────────────────────────────────────────────


def filter_by_data_freshness(
    candidates: list[dict],
    fundamentals_by_isin: dict[str, dict],
    price_history_by_isin: dict[str, list[dict]],
    fundamentals_max_age_days: int = DEFAULT_FRESHNESS_DAYS,
    price_max_age_days: int = 5,
    now: datetime | None = None,
) -> tuple[list[dict], int]:
    filtered: list[dict] = []
    dropped = 0
    # `now` is injectable so callers (snapshot builders, tests) can pin the
    # age reference; default preserves the historic aware-now behavior.
    if now is None:
        now = datetime.now(
            timezone.utc
        )  # tz-ok: aware base for price-date age compare (coerced aware below)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    for c in candidates:
        isin = c["isin"]
        fundamentals = fundamentals_by_isin.get(isin)
        prices = price_history_by_isin.get(isin, [])

        if not is_fundamentals_fresh(
            fundamentals, fundamentals_max_age_days, now=now
        ):
            log.info("  Drop %s (%s): fundamentals stale or missing", c["symbol"], isin)
            dropped += 1
            continue

        if not prices:
            log.info("  Drop %s (%s): no price history", c["symbol"], isin)
            dropped += 1
            continue

        latest_pdate = prices[0].get("date")
        if latest_pdate is None:
            log.info("  Drop %s (%s): latest price missing date", c["symbol"], isin)
            dropped += 1
            continue
        if latest_pdate.tzinfo is None:
            latest_pdate = latest_pdate.replace(tzinfo=timezone.utc)
        age_days = (now - latest_pdate).total_seconds() / 86400.0
        if age_days > price_max_age_days:
            log.info(
                "  Drop %s (%s): latest price %.1fd old (max %d)",
                c["symbol"],
                isin,
                age_days,
                price_max_age_days,
            )
            dropped += 1
            continue

        filtered.append(c)
    return filtered, dropped


def load_price_histories(
    isins: list[str],
    days: int = PRICE_HISTORY_DAYS,
) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for isin in isins:
        history = get_price_history(isin, days=days)
        out[isin] = history
    return out


def load_nifty100_isins() -> list[str]:
    """ISINs for the NIFTY 100 benchmark (relative-strength signals, #99)."""
    return [
        d["isin"]
        for d in Collections.instruments().find(
            {"in_nifty100": True}, {"_id": 0, "isin": 1}
        )
    ]


# ─────────────────────────────────────────────────────────────────────
# Sell-side helpers
# ─────────────────────────────────────────────────────────────────────


def _dec(v) -> Decimal | None:
    """Coerce Mongo / numeric → Decimal."""
    if v is None:
        return None
    if isinstance(v, Decimal128):
        return v.to_decimal()
    if isinstance(v, Decimal):
        return v
    try:
        return Decimal(str(v))
    except Exception:
        return None


def compute_portfolio_value(
    holdings: list[dict],
    latest_prices_by_isin: dict[str, dict],
) -> Decimal:
    """Total portfolio market value in INR.

    Sum of (quantity * latest_close) across all holdings that have a
    price available. Holdings without a price are skipped (their weight
    is implicitly underestimated; this is OK for the relative-weight
    scoring use case).
    """
    total = Decimal("0")
    for h in holdings:
        qty = _dec(h.get("quantity"))
        latest = latest_prices_by_isin.get(h["isin"])
        if qty is None or qty <= 0 or latest is None:
            continue
        px = _dec(latest.get("close"))
        if px is None or px <= 0:
            continue
        total += qty * px
    return total


# ─────────────────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────────────────


def _today_ist_str() -> str:
    now_utc = datetime.now(timezone.utc)  # tz-ok: IST date-string compute, not stored
    now_ist = now_utc + timedelta(hours=5, minutes=30)
    return now_ist.strftime("%Y-%m-%d")


def run_suggestions(
    config: dict | None = None,
    run_type: str = "manual",
    limit: int | None = None,
    dry_run: bool = False,
    top_k_override: int | None = None,
    skip_dossiers: bool = False,
    notify: bool = False,
    direction: SuggestionDirection = "buy",
    variant: str = "champion",
    shadow: bool = False,
    snapshot: "BuySnapshot | SellSnapshot | None" = None,
    create_outcomes: bool = True,
) -> SuggestionRun:
    """Execute one full suggestions run end-to-end.

    F2 (chunk 5): direction selects buy-side (default, back-compat) or
    sell-side pipeline.

    Phase 14.1 (#91): `variant` tags the run (a scoring_variants slug);
    `shadow=True` marks a measurement-only run (no dossiers, no digest,
    is_shadow=True). Scheduled shadows still create tagged outcomes for forward
    scoring; an explicit manual no-notify path may suppress them via
    `create_outcomes=False`. `snapshot` (optional) reuses an already-fetched
    market snapshot so a challenger scores the SAME universe/day as the champion
    instead of re-fetching.

    Args:
        config: scoring config override. Defaults to DEFAULT_CONFIG
            (buy) or DEFAULT_SELL_CONFIG (sell). Passing config
            overrides the default for either direction.
        notify: if True (production runs), send email + ntfy AND create
            outcome-tracking records. Default False so manual/testing
            runs do not spam delivery.
        direction: 'buy' (existing pipeline) or 'sell' (F2).
        variant: run tag (scoring_variants slug); default "champion".
        shadow: measurement-only run flag (skips dossiers/digest).
        snapshot: optional pre-built BuySnapshot/SellSnapshot to reuse.
        create_outcomes: when False (manual --no-notify), suppress ALL outcome
            writes including shadows. When True, normal behavior applies:
            champion writes require notify; shadows always forward-score.
    """
    if direction == "sell":
        if config is None:
            # Phase 14.1 (#96): the live champion config comes from the
            # scoring_variants registry when a champion is filed; otherwise the
            # code default (unchanged until the first promotion).
            config = load_champion_config("sell") or DEFAULT_SELL_CONFIG
        return _run_sell_pipeline(
            config=config,
            run_type=run_type,
            limit=limit,
            dry_run=dry_run,
            top_k_override=top_k_override,
            skip_dossiers=skip_dossiers,
            notify=notify,
            variant=variant,
            shadow=shadow,
            snapshot=snapshot,
            create_outcomes=create_outcomes,
        )
    # Default and back-compat: buy
    if config is None:
        # Phase 14.1 (#96): live champion config from the registry, else default.
        config = load_champion_config("buy") or DEFAULT_CONFIG
    return _run_buy_pipeline(
        config=config,
        run_type=run_type,
        limit=limit,
        dry_run=dry_run,
        top_k_override=top_k_override,
        skip_dossiers=skip_dossiers,
        notify=notify,
        variant=variant,
        shadow=shadow,
        snapshot=snapshot,
        create_outcomes=create_outcomes,
    )


# ─────────────────────────────────────────────────────────────────────
# Phase 14.1 (#91): shared market snapshot
# ─────────────────────────────────────────────────────────────────────
#
# build_*_snapshot does the expensive fetch (universe + fundamentals +
# price history + news signals + earnings) ONCE; score_*_snapshot runs the
# pure scoring over that frozen data. The champion pipeline builds a snapshot
# and scores it; the shadow runner (#91) reuses the SAME snapshot to score
# challenger configs — same universe/day, no extra fetches, no extra cost.


@dataclass
class BuySnapshot:
    universe_size: int
    excluded_held: int
    excluded_rejected: int
    excluded_acted: int
    excluded_stale_data: int
    candidates: list[dict]
    fundamentals_by_isin: dict
    price_history_by_isin: dict
    news_signals_by_isin: dict
    next_earnings_by_isin: dict
    # Phase 14.2 (#99): NIFTY 100 price histories for relative-strength
    # signals. Defaulted so v1/v2 snapshots (and tests) need not populate it;
    # loaded for every cumulative signal set that uses RS (v3-v6).
    benchmark_price_history_by_isin: dict = field(default_factory=dict)
    benchmark_isins: list[str] = field(default_factory=list)


@dataclass
class SellSnapshot:
    universe_size: int
    excluded_rejected: int
    excluded_acted: int
    excluded_stale_data: int
    candidates: list[dict]
    holdings_by_isin: dict
    portfolio_value: Decimal
    fundamentals_by_isin: dict
    price_history_by_isin: dict
    news_signals_by_isin: dict
    next_earnings_by_isin: dict


def build_buy_snapshot(
    cfg: dict | None = None,
    limit: int | None = None,
    now: datetime | None = None,
) -> BuySnapshot:
    """Fetch + freshness-filter the buy-side candidate pool once."""
    cfg = cfg or DEFAULT_CONFIG
    started_at = now or utcnow()
    universe = build_universe()
    universe_size = len(universe)
    log.info("Universe: %d names (NIFTY 100 + watchlist)", universe_size)

    if limit:
        universe = universe[:limit]
        log.info("  --limit applied: %d stocks", len(universe))

    held = get_held_isins()
    # TD1/#43: buy pipeline only honors buy-side (or legacy/direction-less)
    # feedback exclusions.
    excluded = get_excluded_isins(now=started_at, direction="buy")
    filtered, exclusions = filter_universe(universe, held, excluded)
    log.info(
        "Excluded: %d held, %d rejected (90d), %d acted (30d / F5b) "
        "-> %d candidates pre-data-check",
        exclusions["held"],
        exclusions["rejected"],
        exclusions["acted"],
        len(filtered),
    )

    isins = [c["isin"] for c in filtered]
    log.info("Loading fundamentals for %d candidates", len(isins))
    fundamentals_map = get_fundamentals_bulk(isins)
    log.info("  Fundamentals loaded: %d/%d", len(fundamentals_map), len(isins))

    log.info("Loading price history for %d candidates", len(isins))
    price_map = load_price_histories(isins, days=PRICE_HISTORY_DAYS)
    loaded_prices = sum(1 for v in price_map.values() if v)
    log.info("  Price histories loaded: %d/%d", loaded_prices, len(isins))

    log.info("Computing news signals for %d candidates", len(isins))
    news_map = compute_news_signals_bulk(isins, window_days=30)
    candidates_with_news = sum(1 for s in news_map.values() if s.get("has_news"))
    log.info("  Candidates with news: %d/%d", candidates_with_news, len(isins))

    # F14: load earnings calendar so the earnings-proximity gate is active.
    log.info("Loading earnings calendar for %d candidates", len(isins))
    next_earnings_map = get_next_earnings_bulk(isins)
    log.info("  Upcoming earnings events: %d/%d", len(next_earnings_map), len(isins))

    filtered, stale_dropped = filter_by_data_freshness(
        filtered,
        fundamentals_map,
        price_map,
        fundamentals_max_age_days=cfg["freshness"]["fundamentals_max_age_days"],
        price_max_age_days=cfg["freshness"]["prices_max_age_days"],
        now=started_at,
    )
    log.info("After freshness filter: %d candidates", len(filtered))

    # Phase 14.2 (#99): benchmark histories are needed by every cumulative
    # signal set that includes relative strength (v3-v6). Loaded once per
    # snapshot, so the champion and every shadow share the same benchmark.
    benchmark_isins: list[str] = []
    benchmark_map: dict[str, list[dict]] = {}
    if cfg.get("signal_set") in ("v3", "v4", "v5", "v6"):
        benchmark_isins = load_nifty100_isins()
        benchmark_map = load_price_histories(
            benchmark_isins, days=PRICE_HISTORY_DAYS
        )
        log.info(
            "Loaded NIFTY 100 benchmark histories for %d ISINs",
            len(benchmark_isins),
        )

    return BuySnapshot(
        universe_size=universe_size,
        excluded_held=exclusions["held"],
        excluded_rejected=exclusions["rejected"],
        excluded_acted=exclusions["acted"],
        excluded_stale_data=stale_dropped,
        candidates=filtered,
        fundamentals_by_isin=fundamentals_map,
        price_history_by_isin=price_map,
        news_signals_by_isin=news_map,
        next_earnings_by_isin=next_earnings_map,
        benchmark_price_history_by_isin=benchmark_map,
        benchmark_isins=benchmark_isins,
    )


def score_buy_snapshot(snapshot: BuySnapshot, cfg: dict) -> list:
    """Pure buy-side scoring over a frozen snapshot (no fetches)."""
    return score_candidates(
        snapshot.candidates,
        snapshot.fundamentals_by_isin,
        snapshot.price_history_by_isin,
        snapshot.news_signals_by_isin,
        cfg,
        next_earnings_by_isin=snapshot.next_earnings_by_isin,
        benchmark_price_history_by_isin=snapshot.benchmark_price_history_by_isin,
        benchmark_isins=snapshot.benchmark_isins,
    )


def build_sell_snapshot(
    cfg: dict | None = None,
    limit: int | None = None,
    now: datetime | None = None,
) -> SellSnapshot:
    """Fetch + freshness-filter the sell-side (held) candidate pool once."""
    cfg = cfg or DEFAULT_SELL_CONFIG
    started_at = now or utcnow()
    holdings = get_active_holdings_full()
    universe_size = len(holdings)
    log.info("Universe: %d active holdings", universe_size)

    # #80 M7: capture the full holding list BEFORE --limit truncation so
    # portfolio_value always uses ALL active holdings.
    all_holdings_for_pv = holdings
    if limit:
        holdings = holdings[:limit]
        log.info("  --limit applied: %d holdings", len(holdings))

    # TD1/#43: sell pipeline only honors sell-side (or legacy/direction-less)
    # feedback exclusions.
    excluded = get_excluded_isins(now=started_at, direction="sell")
    filtered_holdings, exclusions = filter_sell_universe(holdings, excluded)
    log.info(
        "Excluded: %d rejected (90d), %d acted (30d / F5b) -> %d candidates "
        "pre-data-check",
        exclusions["rejected"],
        exclusions["acted"],
        len(filtered_holdings),
    )

    isins = [h["isin"] for h in filtered_holdings]
    log.info("Loading fundamentals for %d holdings", len(isins))
    fundamentals_map = get_fundamentals_bulk(isins)
    log.info("  Fundamentals loaded: %d/%d", len(fundamentals_map), len(isins))

    log.info("Loading price history for %d holdings", len(isins))
    price_map = load_price_histories(isins, days=PRICE_HISTORY_DAYS)
    loaded_prices = sum(1 for v in price_map.values() if v)
    log.info("  Price histories loaded: %d/%d", loaded_prices, len(isins))

    log.info("Computing news signals for %d holdings", len(isins))
    news_map = compute_news_signals_bulk(isins, window_days=30)
    candidates_with_news = sum(1 for s in news_map.values() if s.get("has_news"))
    log.info("  Holdings with news: %d/%d", candidates_with_news, len(isins))

    log.info("Loading earnings calendar for %d holdings", len(isins))
    next_earnings_map = get_next_earnings_bulk(isins)
    log.info("  Upcoming earnings events: %d/%d", len(next_earnings_map), len(isins))

    # #76 U5-c / #80 M7: portfolio_value denominator = ALL active holdings.
    all_active_isins = [h["isin"] for h in all_holdings_for_pv]
    pv_prices = bulk_get_latest_prices(all_active_isins)
    portfolio_value = compute_portfolio_value(all_holdings_for_pv, pv_prices)
    log.info(
        "  Portfolio value: INR %s (basis for portfolio_weight_pct, all %d "
        "active holdings)",
        portfolio_value,
        len(holdings),
    )

    filtered_holdings, stale_dropped = filter_by_data_freshness(
        filtered_holdings,
        fundamentals_map,
        price_map,
        fundamentals_max_age_days=cfg["freshness"]["fundamentals_max_age_days"],
        price_max_age_days=cfg["freshness"]["prices_max_age_days"],
        now=started_at,
    )
    log.info("After freshness filter: %d holdings", len(filtered_holdings))

    holdings_by_isin = {h["isin"]: h for h in filtered_holdings}
    return SellSnapshot(
        universe_size=universe_size,
        excluded_rejected=exclusions["rejected"],
        excluded_acted=exclusions["acted"],
        excluded_stale_data=stale_dropped,
        candidates=filtered_holdings,
        holdings_by_isin=holdings_by_isin,
        portfolio_value=portfolio_value,
        fundamentals_by_isin=fundamentals_map,
        price_history_by_isin=price_map,
        news_signals_by_isin=news_map,
        next_earnings_by_isin=next_earnings_map,
    )


def score_sell_snapshot(snapshot: SellSnapshot, cfg: dict) -> list:
    """Pure sell-side scoring over a frozen snapshot (no fetches)."""
    return score_sell_candidates(
        snapshot.candidates,
        snapshot.fundamentals_by_isin,
        snapshot.price_history_by_isin,
        snapshot.news_signals_by_isin,
        snapshot.holdings_by_isin,
        snapshot.next_earnings_by_isin,
        snapshot.portfolio_value,
        cfg,
    )


# ─────────────────────────────────────────────────────────────────────
# Phase 14.1 (#91): shadow-variant runner
# ─────────────────────────────────────────────────────────────────────
#
# Each weekly run scores the champion AND up to SHADOW_VARIANTS_MAX registered
# challengers over the SAME snapshot (same universe/day), forward-scored via
# the existing suggestion_outcomes machinery. Shadows are LLM-free (no
# dossiers) and persisted as is_shadow runs; they DO create tagged outcomes
# for forward scoring, but never send a digest. Sequential by design (1 GB
# t3.micro RAM).

SHADOW_VARIANTS_MAX = 3


def load_shadow_variants(
    direction: SuggestionDirection,
    max_n: int = SHADOW_VARIANTS_MAX,
) -> list[dict]:
    """Registered shadow variants for one direction, newest first, capped.

    Reads scoring_variants where status=="shadow" AND direction matches.
    Returns raw docs (need `_id` slug + `config`). An empty registry => []
    (the shadow step is a no-op until a challenger is filed).
    """
    cursor = (
        Collections.scoring_variants()
        .find({"status": "shadow", "direction": direction})
        .sort("created_at", -1)
        .limit(max_n)
    )
    return list(cursor)


def run_shadows_for_direction(
    direction: SuggestionDirection,
    snapshot: BuySnapshot | SellSnapshot,
    run_type: str = "scheduled",
    max_n: int = SHADOW_VARIANTS_MAX,
    create_outcomes: bool = True,
) -> list[SuggestionRun]:
    """Score each registered shadow variant over a shared snapshot; persist each.

    LLM-free (skip_dossiers), no digest, is_shadow=True. Tagged outcomes are
    created for forward scoring when `create_outcomes` is true (the default,
    including the Sunday cron). Manual no-notify passes false so it writes no
    outcomes. One variant failing never aborts the rest. Returns the runs.
    """
    variants = load_shadow_variants(direction, max_n=max_n)
    if not variants:
        log.info("No shadow variants registered for direction=%s", direction)
        return []
    runs: list[SuggestionRun] = []
    for v in variants:
        slug = v.get("_id")
        cfg = v.get("config") or {}
        if not cfg:
            log.warning("Shadow variant %s has no config; skipping", slug)
            continue
        log.info("=== Running shadow variant %s (direction=%s) ===", slug, direction)
        try:
            run = run_suggestions(
                config=cfg,
                run_type=run_type,
                direction=direction,
                variant=slug,
                shadow=True,
                notify=False,
                skip_dossiers=True,
                snapshot=snapshot,
                create_outcomes=create_outcomes,
            )
            runs.append(run)
        except Exception:
            log.exception("Shadow variant %s failed", slug)
    return runs


def _run_buy_pipeline(
    config: dict,
    run_type: str,
    limit: int | None,
    dry_run: bool,
    top_k_override: int | None,
    skip_dossiers: bool,
    notify: bool,
    variant: str = "champion",
    shadow: bool = False,
    snapshot: BuySnapshot | None = None,
    create_outcomes: bool = True,
) -> SuggestionRun:
    cfg = config
    if top_k_override is not None:
        cfg = {**cfg, "top_k": top_k_override}

    started_at = utcnow()
    log.info(
        "=== Buy suggestions run starting (run_type=%s, dry_run=%s, "
        "skip_dossiers=%s, notify=%s) ===",
        run_type,
        dry_run,
        skip_dossiers,
        notify,
    )

    run = SuggestionRun(
        run_date=started_at,
        run_date_ist=_today_ist_str(),
        run_type=run_type if not dry_run else "dry_run",
        status="running",
        started_at=started_at,
        config=cfg,
        top_k=cfg["top_k"],
        direction="buy",
        # Phase 14.1 (#90/#91): champion/challenger run tagging.
        variant=variant,
        scoring_version=str(cfg.get("version", "")),
        git_sha=current_git_sha(),
        is_shadow=shadow,
    )

    try:
        if snapshot is None:
            snapshot = build_buy_snapshot(cfg, limit=limit, now=started_at)
        run.universe_size = snapshot.universe_size
        run.excluded_held = snapshot.excluded_held
        run.excluded_rejected = snapshot.excluded_rejected
        run.excluded_acted = snapshot.excluded_acted
        run.excluded_stale_data = snapshot.excluded_stale_data
        run.candidates_considered = len(snapshot.candidates)

        if not snapshot.candidates:
            run.status = "failed"
            run.error = "Zero candidates after filtering -- check data freshness"
            run.finished_at = utcnow()
            log.error(run.error)
            if not dry_run:
                _persist_run(run)
            return run

        log.info("Scoring %d candidates", len(snapshot.candidates))
        scored = score_buy_snapshot(snapshot, cfg)
        eligible_count = sum(1 for s in scored if s.gates_failed == 0)
        run.candidates_post_gates = eligible_count
        log.info("  Eligible after gates: %d", eligible_count)

        top_k = cfg["top_k"]
        run.all_candidates = scored
        run.top_candidates = [s for s in scored if s.gates_failed == 0][:top_k]
        # Phase 14.1 (#94): per-run signal/gate liveness (computed from the full
        # scored list; the monitor reads this block for the inert-signal alert).
        run.signal_health = compute_signal_health(scored)

        if not shadow and not skip_dossiers and run.top_candidates:
            log.info(
                "Generating dossiers for top %d candidates",
                len(run.top_candidates),
            )
            dossiers = generate_dossiers_for_top_k(
                run.top_candidates,
                snapshot.fundamentals_by_isin,
                direction="buy",
            )
            run.notes = _serialize_dossiers(dossiers)
        else:
            log.info(
                "Skipping dossiers (skip_dossiers=%s, top=%d)",
                skip_dossiers,
                len(run.top_candidates),
            )

        run.status = "success" if eligible_count > 0 else "partial"
        run.finished_at = utcnow()

        if not dry_run:
            inserted_id = _persist_run(run)

            # Phase 14.1 (#92): create outcomes for the champion (notify) AND
            # for shadows (so a challenger is forward-scored) — but send the
            # digest ONLY for the champion. Decoupled on purpose. Manual
            # --no-notify passes create_outcomes=False to suppress all writes.
            if create_outcomes and (notify or shadow) and run.top_candidates:
                try:
                    create_outcomes_for_run(
                        inserted_id,
                        run.run_date,
                        run.top_candidates,
                        direction="buy",
                        variant=run.variant,
                        scoring_version=run.scoring_version,
                    )
                except Exception as exc:
                    log.error("create_outcomes_for_run failed: %s", exc)

            if notify and not shadow and run.top_candidates:
                # Send email + ntfy digest
                try:
                    delivery = send_weekly_digest(run, run_id=run.id)
                    log.info("Digest delivery result: %s", delivery)
                except Exception as exc:
                    log.error("send_weekly_digest failed: %s", exc)

        log.info("=== Top buy candidates ===")
        for c in run.top_candidates[:5]:
            log.info(
                "  #%d %s (%s) -- composite=%.1f conf=%.0f Q=%.0f V=%.0f M=%.0f N=%.0f",
                c.rank,
                c.symbol,
                c.isin,
                c.composite_score,
                c.confidence_score,
                c.quality_score,
                c.valuation_score,
                c.momentum_score,
                c.news_score,
            )

        return run

    except Exception as exc:
        log.exception("Buy suggestions run failed")
        run.status = "failed"
        run.error = f"{type(exc).__name__}: {exc}"
        run.finished_at = utcnow()
        if not dry_run:
            _persist_run(run)
        raise


def _run_sell_pipeline(
    config: dict,
    run_type: str,
    limit: int | None,
    dry_run: bool,
    top_k_override: int | None,
    skip_dossiers: bool,
    notify: bool,
    variant: str = "champion",
    shadow: bool = False,
    snapshot: SellSnapshot | None = None,
    create_outcomes: bool = True,
) -> SuggestionRun:
    """Sell-side pipeline. Universe = active holdings."""
    cfg = config
    if top_k_override is not None:
        cfg = {**cfg, "top_k": top_k_override}

    started_at = utcnow()
    log.info(
        "=== Sell suggestions run starting (run_type=%s, dry_run=%s, "
        "skip_dossiers=%s, notify=%s) ===",
        run_type,
        dry_run,
        skip_dossiers,
        notify,
    )

    run = SuggestionRun(
        run_date=started_at,
        run_date_ist=_today_ist_str(),
        run_type=run_type if not dry_run else "dry_run",
        status="running",
        started_at=started_at,
        config=cfg,
        top_k=cfg["top_k"],
        direction="sell",
        # Phase 14.1 (#90/#91): champion/challenger run tagging.
        variant=variant,
        scoring_version=str(cfg.get("version", "")),
        git_sha=current_git_sha(),
        is_shadow=shadow,
    )

    try:
        if snapshot is None:
            snapshot = build_sell_snapshot(cfg, limit=limit, now=started_at)
        run.universe_size = snapshot.universe_size
        # held is N/A for sell-side; excluded_held stays 0 (model default).
        run.excluded_rejected = snapshot.excluded_rejected
        run.excluded_acted = snapshot.excluded_acted
        run.excluded_stale_data = snapshot.excluded_stale_data
        run.candidates_considered = len(snapshot.candidates)

        if not snapshot.candidates:
            run.status = "failed"
            run.error = "Zero sell candidates after filtering -- check holdings + data freshness"
            run.finished_at = utcnow()
            log.error(run.error)
            if not dry_run:
                _persist_run(run)
            return run

        log.info("Scoring %d sell candidates", len(snapshot.candidates))
        scored = score_sell_snapshot(snapshot, cfg)
        eligible_count = sum(1 for s in scored if s.gates_failed == 0)
        run.candidates_post_gates = eligible_count
        log.info("  Eligible after sell-side gates: %d", eligible_count)

        top_k = cfg["top_k"]
        run.all_candidates = scored
        run.top_candidates = [s for s in scored if s.gates_failed == 0][:top_k]
        # Phase 14.1 (#94): per-run signal/gate liveness (see buy pipeline).
        run.signal_health = compute_signal_health(scored)

        if not shadow and not skip_dossiers and run.top_candidates:
            log.info(
                "Generating sell-side dossiers for top %d candidates",
                len(run.top_candidates),
            )
            dossiers = generate_dossiers_for_top_k(
                run.top_candidates,
                snapshot.fundamentals_by_isin,
                direction="sell",
                holdings_by_isin=snapshot.holdings_by_isin,
                portfolio_value=snapshot.portfolio_value,
                next_earnings_by_isin=snapshot.next_earnings_by_isin,
            )
            run.notes = _serialize_dossiers(dossiers)
        else:
            log.info(
                "Skipping dossiers (skip_dossiers=%s, top=%d)",
                skip_dossiers,
                len(run.top_candidates),
            )

        run.status = "success" if eligible_count > 0 else "partial"
        run.finished_at = utcnow()

        if not dry_run:
            inserted_id = _persist_run(run)

            # Phase 14.1 (#92): outcomes for the champion (notify) AND for
            # shadows (forward-scoring); digest only for the champion. Manual
            # --no-notify passes create_outcomes=False to suppress all writes.
            if create_outcomes and (notify or shadow) and run.top_candidates:
                try:
                    create_outcomes_for_run(
                        inserted_id,
                        run.run_date,
                        run.top_candidates,
                        direction="sell",
                        variant=run.variant,
                        scoring_version=run.scoring_version,
                    )
                except Exception as exc:
                    log.error("create_outcomes_for_run (sell) failed: %s", exc)

            # The production --direction=both cron path emits ONE combined
            # email + ntfy push via the shared digest delivery flow (see
            # scripts/run_weekly_suggestions.py and digest_delivery).
            # This send_weekly_digest call is the standalone --direction=sell
            # path used by manual reruns and ad-hoc testing only.
            if notify and not shadow and run.top_candidates:
                try:
                    delivery = send_weekly_digest(run, run_id=run.id)
                    log.info("Digest delivery (sell) result: %s", delivery)
                except Exception as exc:
                    log.error("send_weekly_digest (sell) failed: %s", exc)

        log.info("=== Top sell candidates ===")
        for c in run.top_candidates[:5]:
            log.info(
                "  #%d %s (%s) -- composite=%.1f conf=%.0f",
                c.rank,
                c.symbol,
                c.isin,
                c.composite_score,
                c.confidence_score,
            )

        return run

    except Exception as exc:
        log.exception("Sell suggestions run failed")
        run.status = "failed"
        run.error = f"{type(exc).__name__}: {exc}"
        run.finished_at = utcnow()
        if not dry_run:
            _persist_run(run)
        raise


# ─────────────────────────────────────────────────────────────────────
# Persistence
# ─────────────────────────────────────────────────────────────────────


def _serialize_dossiers(dossiers: list[dict]) -> str:
    return json.dumps({"dossiers": dossiers}, default=str)


def _persist_run(run: SuggestionRun):
    """Insert the SuggestionRun. Returns the inserted _id (ObjectId)."""
    doc = run.to_mongo()
    result = Collections.suggestion_runs().insert_one(doc)
    # P3-5 (#21): carry the persisted _id on the in-memory run so callers
    # (run_suggestions -> _do_both, send_combined_digest, send_weekly_digest)
    # use it directly instead of re-deriving the latest run via find_one.
    run.id = result.inserted_id
    log.info(
        "Persisted SuggestionRun id=%s status=%s direction=%s",
        result.inserted_id,
        run.status,
        run.direction,
    )
    return result.inserted_id


def get_latest_run(direction: SuggestionDirection | None = None) -> dict | None:
    """Most recent successful/partial run. Optionally filtered by direction.

    Phase 14.1 (#91): shadow runs are EXCLUDED — a persisted shadow run must
    never be returned as the "latest" run (it has no dossiers and a non-champion
    variant). `{"is_shadow": {"$ne": True}}` also matches legacy docs that
    predate the field.
    """
    query: dict = {
        "status": {"$in": ["success", "partial"]},
        "is_shadow": {"$ne": True},
    }
    if direction is not None:
        query["direction"] = direction
    return Collections.suggestion_runs().find_one(
        query,
        sort=[("run_date", -1)],
    )
