"""Idempotent index creation.

Run once at app startup. PyMongo's create_index is idempotent — if an index
with the same key spec already exists it's a no-op.
"""

from __future__ import annotations

import logging

from pymongo import ASCENDING, DESCENDING, IndexModel

from app.db.client import Collections

log = logging.getLogger(__name__)


def ensure_all_indexes() -> dict[str, list[str]]:
    """Create every index our app expects. Returns {collection: [index_names]}."""
    results: dict[str, list[str]] = {}

    # ─── transactions ────────────────────────────────────────────────
    results["transactions"] = Collections.transactions().create_indexes(
        [
            IndexModel(
                [("isin", ASCENDING), ("trade_date", DESCENDING)],
                name="isin_trade_date_desc",
            ),
            IndexModel([("trade_date", DESCENDING)], name="trade_date_desc"),
            IndexModel(
                [("type", ASCENDING), ("isin", ASCENDING), ("trade_date", ASCENDING)],
                name="type_isin_trade_date_asc",  # used for FIFO depletion
            ),
            IndexModel([("source_ref", ASCENDING)], name="source_ref"),
            # master_todo #72 U1-a/b: corporate-action idempotency. Every
            # corp-action ledger row carries a non-empty source_ref (the
            # endpoint auto-generates a deterministic one when the caller omits
            # it). A partial UNIQUE index on non-empty string source_ref makes a
            # double-click / retry insert fail with DuplicateKeyError instead of
            # duplicating the row (a duplicated SPLIT would double-scale every
            # lot via _fifo_replay). Partial so the many BUY/SELL/import rows
            # with no source_ref (absent field or "") never collide. `$gt: ""`
            # matches only string values strictly greater than empty string,
            # i.e. present non-empty strings, and excludes null/missing/"".
            IndexModel(
                [("source_ref", ASCENDING)],
                name="source_ref_unique_nonempty",
                unique=True,
                partialFilterExpression={"source_ref": {"$gt": ""}},
            ),
        ]
    )

    # ─── holdings ────────────────────────────────────────────────────
    # Unique on isin among non-deleted (partial index)
    results["holdings"] = Collections.holdings().create_indexes(
        [
            IndexModel(
                [("isin", ASCENDING)],
                name="isin_unique_active",
                unique=True,
                partialFilterExpression={"deleted_at": None},
            ),
            IndexModel([("deleted_at", ASCENDING)], name="deleted_at"),
            IndexModel([("sector", ASCENDING)], name="sector"),
            IndexModel([("tags", ASCENDING)], name="tags"),
        ]
    )

    # ─── monitored_stocks ────────────────────────────────────────────
    results["monitored_stocks"] = Collections.monitored_stocks().create_indexes(
        [
            IndexModel(
                [("isin", ASCENDING)],
                name="isin_unique_active",
                unique=True,
                partialFilterExpression={"status": "tracking"},
            ),
            IndexModel([("status", ASCENDING)], name="status"),
            IndexModel([("conviction", DESCENDING)], name="conviction_desc"),
            IndexModel(
                [("last_user_interest_at", DESCENDING)], name="last_user_interest_desc"
            ),
        ]
    )

    # ─── news_articles ───────────────────────────────────────────────
    results["news_articles"] = Collections.news_articles().create_indexes(
        [
            IndexModel([("url", ASCENDING)], name="url_unique", unique=True),
            IndexModel([("published_at", DESCENDING)], name="published_desc"),
            IndexModel(
                [("entities_isins", ASCENDING), ("published_at", DESCENDING)],
                name="isins_published_desc",
            ),
            IndexModel(
                [("entities_symbols", ASCENDING), ("published_at", DESCENDING)],
                name="symbols_published_desc",
            ),
            IndexModel([("themes", ASCENDING)], name="themes"),
            IndexModel([("source", ASCENDING)], name="source"),
            # TTL on body_text — actually, we can't TTL a single field, so we'll
            # purge body_text via a scheduled job that runs daily. Index helps the job:
            IndexModel([("body_purged_at", ASCENDING)], name="body_purged_at"),
        ]
    )

    # ─── alerts_log ──────────────────────────────────────────────────
    results["alerts_log"] = Collections.alerts_log().create_indexes(
        [
            IndexModel([("sent_at", DESCENDING)], name="sent_at_desc"),
            IndexModel(
                [("isin", ASCENDING), ("sent_at", DESCENDING)],
                name="isin_sent_desc",
            ),
            IndexModel([("alert_type", ASCENDING)], name="alert_type"),
            IndexModel([("delivery_status", ASCENDING)], name="delivery_status"),
            # master_todo #41 (TD6): dedup query index for the stop-loss
            # rising-edge check (find_one by isin + alert_type, newest sent_at).
            IndexModel(
                [
                    ("isin", ASCENDING),
                    ("alert_type", ASCENDING),
                    ("sent_at", DESCENDING),
                ],
                name="isin_type_sent_desc",
            ),
        ]
    )

    # ─── digests ─────────────────────────────────────────────────────
    results["digests"] = Collections.digests().create_indexes(
        [
            IndexModel(
                [("for_date", DESCENDING), ("digest_type", ASCENDING)],
                name="for_date_type",
            ),
            IndexModel([("generated_at", DESCENDING)], name="generated_at_desc"),
        ]
    )

    # ─── prices_daily ────────────────────────────────────────────────
    results["prices_daily"] = Collections.prices_daily().create_indexes(
        [
            IndexModel(
                [("isin", ASCENDING), ("date", DESCENDING)],
                name="isin_date_unique",
                unique=True,
            ),
            IndexModel([("date", DESCENDING)], name="date_desc"),
            IndexModel(
                [("symbol", ASCENDING), ("date", DESCENDING)], name="symbol_date_desc"
            ),
        ]
    )

    # ─── macro_signals ───────────────────────────────────────────────
    results["macro_signals"] = Collections.macro_signals().create_indexes(
        [
            IndexModel([("date", DESCENDING)], name="date_unique", unique=True),
        ]
    )

    # ─── conversations ───────────────────────────────────────────────
    results["conversations"] = Collections.conversations().create_indexes(
        [
            IndexModel([("created_at", DESCENDING)], name="created_at_desc"),
            IndexModel(
                [("intent", ASCENDING), ("created_at", DESCENDING)],
                name="intent_created_desc",
            ),
            IndexModel(
                [("related_entities_isins", ASCENDING), ("created_at", DESCENDING)],
                name="isins_created_desc",
            ),
            IndexModel([("related_holding_id", ASCENDING)], name="related_holding"),
            IndexModel(
                [("scope", ASCENDING), ("created_at", DESCENDING)],
                name="scope_created_desc",
            ),
        ]
    )

    # ─── instruments ─────────────────────────────────────────────────
    results["instruments"] = Collections.instruments().create_indexes(
        [
            IndexModel(
                [("exchange", ASCENDING), ("symbol", ASCENDING)],
                name="exchange_symbol_unique",
                unique=True,
            ),
            IndexModel([("isin", ASCENDING)], name="isin"),
            IndexModel([("last_seen_at", DESCENDING)], name="last_seen_at_desc"),
            IndexModel([("last_changed_at", DESCENDING)], name="last_changed_at_desc"),
        ]
    )

    # ─── symbol_overrides ────────────────────────────────────────────
    results["symbol_overrides"] = Collections.symbol_overrides().create_indexes(
        [
            IndexModel(
                [("source_broker", ASCENDING), ("source_symbol", ASCENDING)],
                name="broker_symbol_unique",
                unique=True,
            ),
        ]
    )

    # ─── reconciliation_snapshots ────────────────────────────────────
    results["reconciliation_snapshots"] = (
        Collections.reconciliation_snapshots().create_indexes(
            [
                IndexModel([("taken_at", DESCENDING)], name="taken_at_desc"),
                IndexModel(
                    [("type", ASCENDING), ("taken_at", DESCENDING)],
                    name="type_taken_at_desc",
                ),
                IndexModel(
                    [("has_drift", ASCENDING), ("taken_at", DESCENDING)],
                    name="drift_taken_at_desc",
                ),
            ]
        )
    )

    results["prices_intraday"] = Collections.prices_intraday().create_indexes(
        [
            IndexModel(
                [("isin", ASCENDING), ("captured_at", DESCENDING)],
                name="isin_captured_at_desc",
            ),
            IndexModel([("captured_at", DESCENDING)], name="captured_at_desc"),
            # TTL: prices_intraday is append-only (~28 snapshots/holding/day).
            # Expire snapshots after 90 days so the collection stays bounded
            # before Chat 10 GO LIVE (P2-3 / master_todo #12 / TD26). Separate
            # ASC index from captured_at_desc above — same field, different key
            # direction, so both coexist (mirrors cron_heartbeats
            # started_at_ttl + started_at_desc).
            IndexModel(
                [("captured_at", ASCENDING)],
                name="captured_at_ttl",
                expireAfterSeconds=90 * 86400,  # 90 days
            ),
        ]
    )

    # ─── cost_basis_adjustments ──────────────────────────────────────
    # Each row documents one IT-Act-driven divergence between our tax-basis
    # cost and the broker's nominal cost. Used both to compute "broker view"
    # P&L and to render the CA-facing audit trail.
    results["cost_basis_adjustments"] = (
        Collections.cost_basis_adjustments().create_indexes(
            [
                IndexModel(
                    [("effective_date", DESCENDING)], name="effective_date_desc"
                ),
                IndexModel([("isin", ASCENDING)], name="isin"),
                IndexModel([("active", ASCENDING)], name="active"),
            ]
        )
    )

    # ─── transactions_audit ──────────────────────────────────────────
    # Append-only log of every edit/delete on a transaction. Used for the CA-
    # facing audit trail and for explaining retroactive realized-P&L changes.
    results["transactions_audit"] = Collections.transactions_audit().create_indexes(
        [
            IndexModel([("changed_at", DESCENDING)], name="changed_at_desc"),
            IndexModel(
                [("transaction_id", ASCENDING), ("changed_at", DESCENDING)],
                name="transaction_id_changed_at_desc",
            ),
            IndexModel([("isin", ASCENDING)], name="audit_isin"),
        ]
    )

    # ─── monitored_stocks_audit (F10) ────────────────────────────────
    # Append-only log of every /suggestions/{isin}/feedback write.
    # Mirrors transactions_audit. Used to reconstruct feedback history
    # beyond journald log rotation and to power the audit-read endpoints.
    results["monitored_stocks_audit"] = (
        Collections.monitored_stocks_audit().create_indexes(
            [
                IndexModel(
                    [("performed_at", DESCENDING)],
                    name="performed_at_desc",
                ),
                IndexModel(
                    [("isin", ASCENDING), ("performed_at", DESCENDING)],
                    name="isin_performed_at_desc",
                ),
            ]
        )
    )

    results["instruments_fundamentals"] = (
        Collections.instruments_fundamentals().create_indexes(
            [
                IndexModel(
                    [("isin", ASCENDING), ("fetched_at", DESCENDING)],
                    name="isin_fetched_desc",
                ),
                IndexModel(
                    [("isin", ASCENDING)],
                    name="isin_latest_unique",
                    unique=True,
                    # Only the latest snapshot per ISIN is unique. We upsert on isin,
                    # so we keep one current doc per stock. Historical snapshots, if
                    # we ever want them, would go to a separate `instruments_fundamentals_history`
                    # collection — not needed for v1.
                ),
                IndexModel([("fetched_at", DESCENDING)], name="fetched_at_desc"),
            ]
        )
    )

    # ─── instruments_fundamentals_history (Phase 14.1, #95) ──────────
    # Append-only immutable fundamentals snapshots (one doc per ISIN per
    # refresh) so fundamental signals are as-of backtestable. as-of reads use
    # (isin, fetched_at desc); global recency scans use fetched_at desc.
    # No unique constraint (each refresh is a new observation) and no TTL
    # (history is kept).
    results["instruments_fundamentals_history"] = (
        Collections.instruments_fundamentals_history().create_indexes(
            [
                IndexModel(
                    [("isin", ASCENDING), ("fetched_at", DESCENDING)],
                    name="isin_fetched_desc",
                ),
                IndexModel([("fetched_at", DESCENDING)], name="fetched_at_desc"),
            ]
        )
    )

    # ─── suggestion_runs ─────────────────────────────────────────────
    results["suggestion_runs"] = Collections.suggestion_runs().create_indexes(
        [
            IndexModel([("run_date", DESCENDING)], name="run_date_desc"),
            IndexModel(
                [("run_date_ist", DESCENDING), ("run_type", ASCENDING)],
                name="run_date_ist_type",
            ),
            IndexModel([("status", ASCENDING)], name="status"),
            # Phase 14.1 (#92): shadow-run retention. PARTIAL TTL so ONLY
            # is_shadow=True runs expire (540d ~= 18mo); champion runs (no /
            # False is_shadow) never match the partial filter -> kept forever.
            # Separate ASC key from run_date_desc (same field, different
            # direction + options) mirrors prices_intraday / cron_heartbeats.
            IndexModel(
                [("run_date", ASCENDING)],
                name="run_date_shadow_ttl",
                expireAfterSeconds=540 * 86400,
                partialFilterExpression={"is_shadow": True},
            ),
        ]
    )

    # ─── scoring_variants (Phase 14.1, #90) ──────────────────────────
    # Champion/challenger registry. _id is the slug (auto-unique). status +
    # direction for the Engine Lab listing (#96); created_at_desc for recency.
    results["scoring_variants"] = Collections.scoring_variants().create_indexes(
        [
            IndexModel([("status", ASCENDING)], name="status"),
            IndexModel(
                [("direction", ASCENDING), ("status", ASCENDING)],
                name="direction_status",
            ),
            IndexModel([("created_at", DESCENDING)], name="created_at_desc"),
        ]
    )

    # ─── variant_evaluations (Phase 14.1, #93) ───────────────────────
    # Weekly champion/challenger evaluation snapshots. One doc per
    # (variant, direction) per run; the Engine Lab (#96) reads the latest per
    # variant (variant_direction_evaluated_desc) and lists by decision.
    results["variant_evaluations"] = (
        Collections.variant_evaluations().create_indexes(
            [
                IndexModel(
                    [
                        ("variant", ASCENDING),
                        ("direction", ASCENDING),
                        ("evaluated_at", DESCENDING),
                    ],
                    name="variant_direction_evaluated_desc",
                ),
                IndexModel([("decision", ASCENDING)], name="decision"),
                IndexModel([("evaluated_at", DESCENDING)], name="evaluated_at_desc"),
            ]
        )
    )

    # ─── suggestion_outcomes ─────────────────────────────────────────
    results["suggestion_outcomes"] = Collections.suggestion_outcomes().create_indexes(
        [
            IndexModel(
                [("isin", ASCENDING), ("suggested_at", DESCENDING)],
                name="isin_suggested_desc",
            ),
            IndexModel([("suggested_at", DESCENDING)], name="suggested_at_desc"),
            IndexModel([("tracking_status", ASCENDING)], name="tracking_status"),
            IndexModel(
                [("suggestion_run_id", ASCENDING)],
                name="suggestion_run_id",
            ),
        ]
    )

    # ─── tavily_quota ────────────────────────────────────────────────
    results["tavily_quota"] = Collections.tavily_quota().create_indexes(
        [
            IndexModel(
                [("date_utc", ASCENDING)],
                name="date_unique",
                unique=True,
            ),
        ]
    )

    results["digest_deliveries"] = Collections.digest_deliveries().create_indexes(
        [
            IndexModel([("sent_at", DESCENDING)], name="sent_at_desc"),
            IndexModel([("run_id", ASCENDING)], name="run_id"),
        ]
    )

    # ─── cron_heartbeats (F4) ────────────────────────────────────────
    # One doc per cron run; TTL'd at 60 days so the collection stays bounded.
    # Read by /cron/heartbeats endpoint and by scripts/cron_health_check.py.
    results["cron_heartbeats"] = Collections.cron_heartbeats().create_indexes(
        [
            IndexModel(
                [("cron_name", ASCENDING), ("started_at", DESCENDING)],
                name="cron_started_desc",
            ),
            IndexModel([("started_at", DESCENDING)], name="started_at_desc"),
            IndexModel(
                [("started_at", ASCENDING)],
                name="started_at_ttl",
                expireAfterSeconds=60 * 86400,  # 60 days
            ),
        ]
    )

    results["earnings_calendar"] = Collections.earnings_calendar().create_indexes(
        [
            IndexModel(
                [("isin", ASCENDING), ("earnings_date", ASCENDING)],
                name="isin_earnings_date_unique",
                unique=True,
            ),
            IndexModel(
                [("earnings_date", ASCENDING)],
                name="earnings_date_asc",
            ),
            IndexModel([("isin", ASCENDING)], name="isin"),
            IndexModel([("fetched_at", DESCENDING)], name="fetched_at_desc"),
        ]
    )

    # ─── dividend_announcements (#65) ────────────────────────────────
    # Announced cash dividends per (isin, ex_date) from yfinance. Unique on
    # (isin, ex_date) so the weekly replace-window upsert is idempotent;
    # ex_date_desc for the drift-matrix scan; isin for per-name lookups.
    results["dividend_announcements"] = (
        Collections.dividend_announcements().create_indexes(
            [
                IndexModel(
                    [("isin", ASCENDING), ("ex_date", ASCENDING)],
                    name="isin_ex_date_unique",
                    unique=True,
                ),
                IndexModel(
                    [("ex_date", DESCENDING)],
                    name="ex_date_desc",
                ),
                IndexModel([("isin", ASCENDING)], name="isin"),
            ]
        )
    )

    # ─── recompute_locks (TD20) ──────────────────────────────────────
    # Per-ISIN advisory locks serializing recompute_holding (one doc per
    # in-flight recompute, _id == isin). The TTL index reclaims a lock if a
    # holder process crashes mid-recompute; normal release is an explicit
    # delete_one in the lock context manager. 60s is ~1000x a typical <50ms
    # recompute, so it never reaps a legitimately-held lock.
    results["recompute_locks"] = Collections.recompute_locks().create_indexes(
        [
            IndexModel(
                [("acquired_at", ASCENDING)],
                name="acquired_at_ttl",
                expireAfterSeconds=60,
            ),
        ]
    )

    # ─── suggestion_run_locks (#55-followup: manual-run guard) ────────
    # One doc per in-flight MANUAL suggestions run, _id == direction
    # ("buy"/"sell"). Inserted fail-fast to claim, deleted to release; the
    # TTL reclaims the lock if the background task's process crashes
    # mid-run. 900s (15 min) is comfortably longer than a worst-case
    # ~10-min both-sides run yet short enough that a crashed run frees the
    # button the same session. Mirrors recompute_locks (TD20).
    results["suggestion_run_locks"] = (
        Collections.suggestion_run_locks().create_indexes(
            [
                IndexModel(
                    [("started_at", ASCENDING)],
                    name="started_at_ttl",
                    expireAfterSeconds=900,
                ),
            ]
        )
    )
    return results
