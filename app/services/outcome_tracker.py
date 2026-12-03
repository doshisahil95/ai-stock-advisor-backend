"""Outcome tracking for past suggestions.

Daily cron snapshots prices for all non-expired outcomes and computes excess
return vs an equal-weighted NIFTY 100 benchmark at 30/60/90/180-day windows.

Note: the SuggestionOutcome.nifty_at_* fields hold the EW NIFTY 100 RETURN
(percent) for the matching window, not a price. We treat the synthetic
benchmark as a single number per window per outcome.

Important design choice (changed in Commit A.5):
    Snapshot eligibility is gated on tracking_status != "expired", NOT on
    tracking_status == "open". This means once a user clicks "Acted",
    "Passed", or "Rejected" on a suggestion, the system continues to fill
    30/60/90/180-day price data for that outcome until expiry. Per-bucket
    performance comparisons (acted vs passed vs rejected vs no-action) thus
    remain measurable.

    tracking_status records WHAT THE USER DID with the suggestion. It is not
    a gate on data collection.
"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Any

from bson import Decimal128, ObjectId

from app.db.client import Collections
from app.models._common import utcnow
from app.models.suggestion import SuggestionOutcome

log = logging.getLogger(__name__)

WINDOWS_DAYS = [30, 60, 90, 180]
EXPIRY_DAYS = 180


def _dec(v: Any) -> Decimal | None:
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


def _flt(v: Any) -> float | None:
    d = _dec(v)
    return float(d) if d is not None else None


def _average_ranks(values: list[float]) -> list[float]:
    """Ranks 1..n with ties resolved to the average rank (fractional).

    Pure stdlib (no scipy). Used by spearman_ic for the Phase-14 (#86)
    accuracy baseline.
    """
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman_ic(xs: list[float], ys: list[float]) -> float | None:
    """Spearman rank correlation between two equal-length sequences.

    Phase 14.0 (#86): the "rank IC" baseline — correlate a candidate's
    predicted quality (composite score at suggestion time) with its realized
    forward excess return. Positive => higher-scored picks did better.
    Returns None when fewer than 2 paired points exist or either series is
    constant (a constant series carries no rank information). Pure stdlib;
    the shared stats helper #93's evaluate_variants and #87's attribution
    service will reuse.
    """
    n = min(len(xs), len(ys))
    if n < 2:
        return None
    rx = _average_ranks(xs[:n])
    ry = _average_ranks(ys[:n])
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = sum((a - mx) ** 2 for a in rx)
    dy = sum((b - my) ** 2 for b in ry)
    if dx <= 0 or dy <= 0:
        return None
    return num / (dx ** 0.5 * dy ** 0.5)


def mean(values: list[float]) -> float | None:
    """Arithmetic mean, or None for an empty list. Shared #93 stats helper."""
    return sum(values) / len(values) if values else None


def hit_rate_pct(values: list[float]) -> float | None:
    """Percent of values strictly > 0 (a 'win'), or None for an empty list.

    Shared #93 stats helper: 'hit rate' = fraction of outcomes whose
    (sign-flipped) excess return was positive.
    """
    if not values:
        return None
    return round(sum(1 for v in values if v > 0) / len(values) * 100, 1)


def bootstrap_mean_ci(
    diffs: list[float],
    n_resamples: int = 1000,
    ci_level: float = 0.95,
    seed: int = 42,
) -> tuple[float | None, float | None]:
    """Percentile bootstrap CI for the mean of `diffs` (Phase 14.1, #93).

    Pure stdlib (no numpy/scipy), deterministic via `seed`, so the promotion
    gate's confidence interval is reproducible and testable. Resamples `diffs`
    with replacement `n_resamples` times and returns the (ci_level) percentile
    interval of the resampled means as (low, high). Returns (None, None) when
    fewer than 2 diffs exist (a CI over a single point is meaningless).
    """
    n = len(diffs)
    if n < 2:
        return (None, None)
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_resamples):
        total = 0.0
        for _ in range(n):
            total += diffs[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    alpha = (1.0 - ci_level) / 2.0
    lo_i = int(alpha * n_resamples)
    hi_i = min(n_resamples - 1, int((1.0 - alpha) * n_resamples) - 1)
    if lo_i < 0:
        lo_i = 0
    return (means[lo_i], means[hi_i])


def create_outcomes_for_run(
    run_id: ObjectId,
    run_date: datetime,
    top_candidates: list,
    direction: str = "buy",
    variant: str = "champion",
    scoring_version: str = "",
) -> int:
    """Create SuggestionOutcome records for each top-K candidate at run time.

    Idempotent: skips if an outcome already exists for this (isin, run_id).

    F2 (chunk 5): direction stamped on each outcome. Default 'buy' so
    pre-F2 callers continue to work. compute_system_performance uses
    direction to sign-flip excess_return for sell-side aggregates.

    Phase 14.1 (#90): variant + scoring_version stamped so forward scoring is
    attributable to the scoring config that produced the parent run. Defaults
    keep pre-#90 callers working (champion).
    """
    coll = Collections.suggestion_outcomes()
    now = utcnow()
    created = 0
    for c in top_candidates:
        if coll.find_one({"isin": c.isin, "suggestion_run_id": run_id}):
            continue
        suggested_price = (
            c.current_price if c.current_price is not None else Decimal("0")
        )
        outcome = SuggestionOutcome(
            isin=c.isin,
            symbol=c.symbol,
            suggestion_run_id=run_id,
            suggested_at=run_date,
            suggested_at_price=suggested_price,
            suggested_rank=c.rank,
            suggested_composite_score=c.composite_score,
            tracking_status="open",
            direction=direction,
            variant=variant,
            scoring_version=scoring_version,
            created_at=now,
            updated_at=now,
        )
        doc = outcome.to_mongo()
        doc["suggestion_run_id"] = run_id  # ensure it's not coerced to None
        coll.insert_one(doc)
        created += 1
    log.info(
        "Created %d new outcome records for run (direction=%s)",
        created,
        direction,
    )
    return created


def _compute_nifty100_ew_return(
    isins: list[str],
    from_date: datetime,
    to_date: datetime,
    cache: dict | None = None,
) -> float | None:
    """Equal-weighted NIFTY 100 return between two dates (percent).

    Phase 14.1 (#92): `cache` (a dict keyed by (from_date, to_date)) memoizes
    within a single `snapshot_open_outcomes` call. Every candidate from one run
    shares `suggested_at` (and therefore target_date), so this collapses the
    per-outcome recompute from O(candidates) to O(1) per (run, window). The
    cache is per-call (no module global), so there is no cross-run/test leakage;
    `isins` is constant within a call so keying on the dates alone is correct.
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
                {"close": 1, "date": 1},
            )
            .sort("date", -1)
            .limit(1)
        )
        history_to = list(
            Collections.prices_daily()
            .find(
                {"isin": isin, "date": {"$lte": to_date}},
                {"close": 1, "date": 1},
            )
            .sort("date", -1)
            .limit(1)
        )
        if not history_from or not history_to:
            continue
        p_from = _flt(history_from[0]["close"])
        p_to = _flt(history_to[0]["close"])
        if p_from is None or p_to is None or p_from <= 0:
            continue
        returns.append((p_to / p_from - 1) * 100)
    result = sum(returns) / len(returns) if returns else None
    if cache is not None:
        cache[key] = result
    return result


def snapshot_open_outcomes() -> dict:
    """Daily cron: for each non-expired outcome, snapshot prices at the relevant windows.

    Name kept for backward compatibility with cron entries / docs, but the
    selection now includes outcomes labeled 'open', 'acted', 'passed', and
    'rejected'. Only 'expired' outcomes are skipped. See module docstring.
    """
    now = datetime.now(
        timezone.utc
    )  # tz-ok: aware base for in-memory holding-period diffs (suggested_at coerced aware)
    coll = Collections.suggestion_outcomes()

    active_outcomes = list(coll.find({"tracking_status": {"$ne": "expired"}}))
    nifty100_isins = [
        d["isin"]
        for d in Collections.instruments().find(
            {"in_nifty100": True},
            {"_id": 0, "isin": 1},
        )
    ]
    stats = {
        "active_outcomes": len(active_outcomes),
        "snapshots_30d": 0,
        "snapshots_60d": 0,
        "snapshots_90d": 0,
        "snapshots_180d": 0,
        "expired": 0,
    }
    # #92: per-call NIFTY-EW memo, keyed by (from_date, to_date). All candidates
    # from one run share suggested_at, so this collapses the recompute.
    nifty_cache: dict = {}

    for outcome in active_outcomes:
        suggested_at = outcome["suggested_at"]
        if suggested_at.tzinfo is None:
            suggested_at = suggested_at.replace(tzinfo=timezone.utc)
        days_since = (now - suggested_at).days
        updates: dict[str, Any] = {"updated_at": utcnow()}

        for window_days in WINDOWS_DAYS:
            field_name = f"price_at_{window_days}d"
            nifty_field = f"nifty_at_{window_days}d"
            excess_field = f"excess_return_{window_days}d"

            # #80 M5: guard each sub-field independently. The old code skipped
            # the entire window when field_name was already set, which meant:
            # if field_name landed on run N (stock price found) but nifty_ret
            # was None that run → excess_field never written → run N+1 sees
            # field_name is not None → continue → excess_return permanently
            # missing. Fix: only skip if BOTH the price AND the excess are set.
            price_already_set = outcome.get(field_name) is not None
            excess_already_set = outcome.get(excess_field) is not None
            if price_already_set and excess_already_set:
                continue
            if days_since < window_days:
                continue

            target_date = suggested_at + timedelta(days=window_days)

            # Re-use the already-persisted stock price if available, avoiding
            # a redundant DB read on the excess-fill-in run.
            if price_already_set:
                # Only need to fill in the excess — look up the price from DB
                # (it's stored on the outcome doc, read via Decimal128 accessor).
                raw_price = outcome.get(field_name)
                stock_price = _dec(raw_price)
            else:
                price_at = list(
                    Collections.prices_daily()
                    .find(
                        {"isin": outcome["isin"], "date": {"$lte": target_date}},
                        {"close": 1, "date": 1},
                    )
                    .sort("date", -1)
                    .limit(1)
                )
                if not price_at:
                    continue
                stock_price = _dec(price_at[0]["close"])
                if stock_price is None:
                    continue
                updates[field_name] = Decimal128(str(stock_price))

            if stock_price is None:
                continue

            if not excess_already_set:
                nifty_ret = _compute_nifty100_ew_return(
                    nifty100_isins,
                    suggested_at,
                    target_date,
                    cache=nifty_cache,
                )
                if nifty_ret is not None:
                    updates[nifty_field] = Decimal128(str(round(nifty_ret, 4)))

                suggested_price = _flt(outcome.get("suggested_at_price"))
                if suggested_price and suggested_price > 0:
                    stock_ret = (float(stock_price) / suggested_price - 1) * 100
                    if nifty_ret is not None:
                        updates[excess_field] = round(stock_ret - nifty_ret, 4)

            stats[f"snapshots_{window_days}d"] += 1

        # Expire only after the longest window has had a chance to land.
        # We never auto-flip user-labeled outcomes (acted/passed/rejected)
        # back to "expired" -- the user's label is the final state. Only
        # outcomes still labeled "open" expire.
        if days_since >= EXPIRY_DAYS and outcome["tracking_status"] == "open":
            updates["tracking_status"] = "expired"
            stats["expired"] += 1

        if len(updates) > 1:
            coll.update_one({"_id": outcome["_id"]}, {"$set": updates})

    log.info(
        "Outcome snapshot complete: %d active, snapshots 30d=%d 60d=%d 90d=%d 180d=%d, expired=%d",
        stats["active_outcomes"],
        stats["snapshots_30d"],
        stats["snapshots_60d"],
        stats["snapshots_90d"],
        stats["snapshots_180d"],
        stats["expired"],
    )
    return stats


def compute_system_performance(
    direction: str | None = None,
    variant: str | None = "champion",
) -> dict:
    """Aggregate performance metrics across all tracked outcomes.

    Now also breaks out per-window aggregates by tracking_status bucket so
    you can see whether your 'acted' picks beat your 'passed' picks beat
    your 'rejected' picks.

    F2 (chunk 5): direction filter + sign-flip semantics.
      - direction=None    -> aggregate across BOTH buy and sell outcomes.
                             Cross-direction average is statistically muddy
                             (you're mixing semantics) — keep for legacy
                             callers but prefer passing a direction.
      - direction='buy'   -> only buy outcomes; excess_return interpreted
                             literally (positive = engine helpful).
      - direction='sell'  -> only sell outcomes; excess_return is SIGN-FLIPPED
                             per outcome before aggregation so 'higher is
                             better' framing is consistent: a stock that fell
                             after the engine suggested selling = good = the
                             flipped value is positive.

    Pre-F2 outcomes (no direction field) default to 'buy' via the Pydantic
    default and the Mongo query handles them by including {direction: 'buy'}
    OR {direction: {$exists: False}} when direction='buy' is requested.

    Phase 14.1 (#92): `variant` filters by the scoring config that produced
    each outcome. Default "champion" (matches {"variant":"champion"} OR the
    field absent — legacy/pre-#90 outcomes) so the baseline stays champion-only
    and is numerically unchanged now that shadow runs also create outcomes.
    Pass a slug for one challenger, or variant=None for all variants (mixed —
    diagnostics only).
    """
    coll = Collections.suggestion_outcomes()

    # Direction + variant filters, applied to ALL queries below.
    filters: list[dict] = []
    if direction is None:
        pass
    elif direction == "buy":
        # Include pre-F2 outcomes that don't have the field.
        filters.append(
            {"$or": [{"direction": "buy"}, {"direction": {"$exists": False}}]}
        )
    else:
        filters.append({"direction": direction})
    if variant == "champion":
        # Legacy/pre-#90 outcomes have no variant field -> treat as champion.
        filters.append(
            {"$or": [{"variant": "champion"}, {"variant": {"$exists": False}}]}
        )
    elif variant is not None:
        filters.append({"variant": variant})

    if not filters:
        base_filter: dict = {}
    elif len(filters) == 1:
        base_filter = filters[0]
    else:
        base_filter = {"$and": filters}

    def _q(extra: dict) -> dict:
        # #80 L4: combine base_filter + extra via $and unconditionally. The old
        # {**base, **extra} spread was safe for today's callers (extra never
        # shared a key with base) but would silently clobber a colliding key
        # (e.g. a future 'direction' in extra overwriting base's direction). An
        # explicit $and preserves BOTH clauses regardless of overlap or $or.
        if not base_filter:
            return extra
        if not extra:
            return base_filter
        return {"$and": [base_filter, extra]}

    flip = direction == "sell"

    result: dict[str, Any] = {
        "windows": {},
        "direction": direction,
        "total_outcomes_tracked": coll.count_documents(base_filter or {}),
        "open": coll.count_documents(_q({"tracking_status": "open"})),
        "acted": coll.count_documents(_q({"tracking_status": "acted"})),
        "passed": coll.count_documents(_q({"tracking_status": "passed"})),
        "rejected": coll.count_documents(_q({"tracking_status": "rejected"})),
        "expired": coll.count_documents(_q({"tracking_status": "expired"})),
    }
    bucket_keys = ("open", "acted", "passed", "rejected", "expired")
    for window_days in WINDOWS_DAYS:
        excess_field = f"excess_return_{window_days}d"
        nifty_field = f"nifty_at_{window_days}d"
        price_field = f"price_at_{window_days}d"
        cursor = coll.find(
            _q({excess_field: {"$exists": True, "$ne": None}}),
            {
                "suggested_at_price": 1,
                "suggested_composite_score": 1,
                price_field: 1,
                nifty_field: 1,
                excess_field: 1,
                "tracking_status": 1,
                "symbol": 1,
            },
        )

        excess_returns: list[float] = []
        stock_returns: list[float] = []
        nifty_returns: list[float] = []
        per_bucket: dict[str, list[float]] = {k: [] for k in bucket_keys}
        # #86: paired (predicted composite score, realized excess) for rank IC.
        ic_x: list[float] = []
        ic_y: list[float] = []

        for o in cursor:
            ex = _flt(o.get(excess_field))
            if ex is not None:
                # F2: sell-side outcomes -- invert sign so 'higher is better'
                # framing is consistent regardless of direction.
                if flip:
                    ex = -ex
                excess_returns.append(ex)
                bucket = o.get("tracking_status", "open")
                if bucket in per_bucket:
                    per_bucket[bucket].append(ex)
                score = _flt(o.get("suggested_composite_score"))
                if score is not None:
                    ic_x.append(score)
                    ic_y.append(ex)
            sp = _flt(o.get("suggested_at_price"))
            pp = _flt(o.get(price_field))
            if sp and pp and sp > 0:
                stock_returns.append((pp / sp - 1) * 100)
            nr = _flt(o.get(nifty_field))
            if nr is not None:
                nifty_returns.append(nr)

        n = len(excess_returns)
        rank_ic = spearman_ic(ic_x, ic_y)
        result["windows"][f"{window_days}d"] = {
            "samples": n,
            "avg_excess_return_pct": round(sum(excess_returns) / n, 2) if n else None,
            "avg_stock_return_pct": round(sum(stock_returns) / len(stock_returns), 2)
            if stock_returns
            else None,
            "avg_nifty_return_pct": round(sum(nifty_returns) / len(nifty_returns), 2)
            if nifty_returns
            else None,
            "win_rate_pct": round(sum(1 for r in excess_returns if r > 0) / n * 100, 1)
            if n
            else None,
            # #86: rank IC = Spearman(predicted composite score, realized excess).
            "rank_ic": round(rank_ic, 4) if rank_ic is not None else None,
            "rank_ic_samples": len(ic_x),
            "by_bucket": {
                k: {
                    "samples": len(v),
                    "avg_excess_return_pct": round(sum(v) / len(v), 2) if v else None,
                    "win_rate_pct": round(sum(1 for r in v if r > 0) / len(v) * 100, 1)
                    if v
                    else None,
                }
                for k, v in per_bucket.items()
            },
        }
    # #86: history depth — empirically answers "how much history exists".
    oldest = coll.find_one(
        _q({}), projection={"suggested_at": 1}, sort=[("suggested_at", 1)]
    )
    newest = coll.find_one(
        _q({}), projection={"suggested_at": 1}, sort=[("suggested_at", -1)]
    )

    def _iso(dt: Any) -> str | None:
        if dt is None:
            return None
        return dt.isoformat() if isinstance(dt, datetime) else str(dt)

    result["oldest_suggested_at"] = _iso(oldest.get("suggested_at")) if oldest else None
    result["newest_suggested_at"] = _iso(newest.get("suggested_at")) if newest else None
    return result
