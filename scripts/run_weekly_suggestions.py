"""Cron wrapper: run weekly suggestions (buy and/or sell), instrumented with heartbeat.

F2 (chunk 6):
- --direction=buy|sell|both (default 'buy').
- 'both' runs buy then sell sequentially under ONE heartbeat (cron_heartbeats
  logs one row, not two) and emits ONE combined digest via
  digest_delivery.send_combined_digest. This is the production cron path.
- 'buy' or 'sell' alone behave as before with their own heartbeat + digest.

Heartbeat job names:
  buy      -> 'weekly_suggestions'
  sell     -> 'weekly_suggestions_sell'
  both     -> 'weekly_suggestions' (umbrella row records both)
"""

from __future__ import annotations

import argparse
import logging
import sys
from contextlib import contextmanager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("run_weekly_suggestions")


class _SuggestionRunInFlight(Exception):
    """A run for this direction is already in flight (manual OR another cron)."""


@contextmanager
def _direction_lock(direction: str):
    """#76 U5-f: acquire the SAME per-direction advisory lock the manual
    `POST /suggestions/run` uses (suggestion_run_locks, _id==direction), so a
    manual "Run now" and the Sunday cron can never run the same direction
    concurrently. The manual router claimed this lock but the cron never did —
    so an overlapping manual run raced the cron. The lock is claimed by whoever
    starts first; the loser fails fast. A 900s TTL reclaims a crashed holder.
    """
    from datetime import datetime, timezone  # local: keep top-of-file fast

    from pymongo.errors import DuplicateKeyError

    from app.db.client import Collections

    now = datetime.now(timezone.utc).replace(tzinfo=None)  # tz-ok: naive-UTC lock stamp
    try:
        Collections.suggestion_run_locks().insert_one(
            {"_id": direction, "started_at": now}
        )
    except DuplicateKeyError as exc:
        raise _SuggestionRunInFlight(
            f"a {direction} suggestions run is already in flight"
        ) from exc
    try:
        yield
    finally:
        Collections.suggestion_run_locks().delete_one({"_id": direction})


def _run_single(
    direction: str, notify: bool, skip_dossiers: bool = False
) -> tuple[int, dict]:
    """Run one direction. Returns (exit_code, metadata dict for heartbeat)."""
    from app.services.suggestion_engine import run_suggestions

    run = run_suggestions(
        run_type="scheduled",
        notify=notify,
        direction=direction,
        skip_dossiers=skip_dossiers,
    )
    meta = {
        f"{direction}_status": run.status,
        f"{direction}_top": len(run.top_candidates),
        f"{direction}_eligible": run.candidates_post_gates,
        f"{direction}_universe": run.universe_size,
    }
    exit_code = 0 if run.status in ("success", "partial") else 1
    return exit_code, meta, run


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Weekly suggestions cron entrypoint with heartbeat instrumentation",
    )
    parser.add_argument(
        "--direction",
        choices=("buy", "sell", "both"),
        default="buy",
        help=(
            "Which side to run. 'both' runs buy then sell back-to-back under "
            "ONE heartbeat and emits ONE combined digest."
        ),
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help=(
            "Skip ALL outcome writes (champion and shadow) + email/ntfy "
            "digest. Use for manual reruns. Scheduled cron uses notify=True."
        ),
    )
    parser.add_argument(
        "--skip-dossiers",
        action="store_true",
        help=(
            "Skip Claude dossier generation. Smoke-test only -- the persisted "
            "run will have no narratives. Do NOT use for scheduled production."
        ),
    )
    args = parser.parse_args()
    notify = not args.no_notify
    skip_dossiers = args.skip_dossiers
    # Late imports: keep top-of-file fast in case heartbeat fails to import.
    from app.services.cron_heartbeat_service import cron_run

    if args.direction == "buy":
        job_name = "weekly_suggestions"

        def _do_buy():
            with _direction_lock("buy"):  # #76 U5-f
                exit_code, meta, _run = _run_single(
                    "buy", notify=notify, skip_dossiers=skip_dossiers
                )
            if exit_code != 0:
                raise RuntimeError(f"buy pipeline status={meta.get('buy_status')}")
            return meta

        with cron_run(job_name) as ctx:
            # #75 U4-b: assign into ctx.metadata (the persisted dict), not
            # ctx.meta — the latter was a throwaway attribute _persist never
            # read, so every weekly_suggestions heartbeat stored empty metadata
            # (buy/sell status + counts lost for forensics).
            try:
                ctx.metadata.update(_do_buy())
            except _SuggestionRunInFlight as exc:
                log.warning("Skipping buy cron run: %s", exc)
                ctx.mark_skipped(f"run_in_flight: {exc}")
        return 0

    if args.direction == "sell":
        job_name = "weekly_suggestions_sell"

        def _do_sell():
            with _direction_lock("sell"):  # #76 U5-f
                exit_code, meta, _run = _run_single(
                    "sell", notify=notify, skip_dossiers=skip_dossiers
                )
            if exit_code != 0:
                raise RuntimeError(f"sell pipeline status={meta.get('sell_status')}")
            return meta

        with cron_run(job_name) as ctx:
            try:
                ctx.metadata.update(_do_sell())  # #75 U4-b: was ctx.meta (throwaway)
            except _SuggestionRunInFlight as exc:
                log.warning("Skipping sell cron run: %s", exc)
                ctx.mark_skipped(f"run_in_flight: {exc}")
        return 0

    # direction == "both": one heartbeat, sequential runs, combined digest.
    # IMPORTANT: we call run_suggestions with notify=False per side so we don't
    # send two separate digests; then we emit ONE combined digest at the end.
    job_name = "weekly_suggestions"  # umbrella row, same as buy alone

    def _do_both():
        from app.services.suggestion_engine import (
            build_buy_snapshot,
            build_sell_snapshot,
            run_shadows_for_direction,
            run_suggestions,
        )
        from app.services.digest_delivery import send_combined_digest
        from app.services.outcome_tracker import create_outcomes_for_run
        from app.services.scoring_service import DEFAULT_CONFIG, DEFAULT_SELL_CONFIG
        from app.services.variant_service import load_champion_config

        log.info("=== Running BOTH directions (F2 combined cron path) ===")

        # #76 U5-f: hold the per-direction advisory lock around each side so a
        # manual "Run now" for the same direction can't run concurrently. If a
        # manual run already holds a side's lock we skip that side (fresh data
        # is already being produced) rather than double-run it.
        # Phase 14.1 (#91): build each side's snapshot ONCE and reuse it for the
        # champion AND its challengers (same universe/day). Shadows run right
        # after their champion (LLM-free, bounded memory); the combined digest is
        # emitted after both champion runs as before.
        # 1. Buy run -- notify=False, we'll combine deliveries below.
        # Phase 14.1 (#96): resolve the LIVE champion config from the registry
        # (fallback to the code default) and build the snapshot with it so the
        # champion + its shadows share the same freshness-filtered universe.
        buy_cfg = load_champion_config("buy") or DEFAULT_CONFIG
        with _direction_lock("buy"):
            buy_snapshot = build_buy_snapshot(buy_cfg)
            buy_run = run_suggestions(
                config=buy_cfg,
                run_type="scheduled",
                notify=False,
                direction="buy",
                skip_dossiers=skip_dossiers,
                snapshot=buy_snapshot,
            )
        log.info(
            "  buy:  status=%s top=%d", buy_run.status, len(buy_run.top_candidates)
        )
        try:
            buy_shadows = run_shadows_for_direction(
                "buy", buy_snapshot, run_type="scheduled", create_outcomes=notify
            )
        except Exception:
            log.exception("buy shadow-variant step failed")
            buy_shadows = []
        log.info("  buy shadows: %d", len(buy_shadows))
        del buy_snapshot

        # 2. Sell run -- notify=False, same reason.
        sell_cfg = load_champion_config("sell") or DEFAULT_SELL_CONFIG
        with _direction_lock("sell"):
            sell_snapshot = build_sell_snapshot(sell_cfg)
            sell_run = run_suggestions(
                config=sell_cfg,
                run_type="scheduled",
                notify=False,
                direction="sell",
                skip_dossiers=skip_dossiers,
                snapshot=sell_snapshot,
            )
        log.info(
            "  sell: status=%s top=%d", sell_run.status, len(sell_run.top_candidates)
        )
        try:
            sell_shadows = run_shadows_for_direction(
                "sell", sell_snapshot, run_type="scheduled", create_outcomes=notify
            )
        except Exception:
            log.exception("sell shadow-variant step failed")
            sell_shadows = []
        log.info("  sell shadows: %d", len(sell_shadows))
        del sell_snapshot

        # 3. Outcomes for BOTH directions, only if notify is on (production).
        if notify:
            # P3-5 (#21): run_suggestions now carries the persisted _id on the
            # returned SuggestionRun (set in _persist_run), so attach outcomes
            # via buy_run.id / sell_run.id directly instead of re-deriving the
            # most-recent run per direction with find_one.
            if buy_run.id and buy_run.top_candidates:
                try:
                    create_outcomes_for_run(
                        buy_run.id,
                        buy_run.run_date,
                        buy_run.top_candidates,
                        direction="buy",
                        variant=buy_run.variant,
                        scoring_version=buy_run.scoring_version,
                    )
                except Exception:
                    log.exception("create_outcomes_for_run (buy) failed")

            if sell_run.id and sell_run.top_candidates:
                try:
                    create_outcomes_for_run(
                        sell_run.id,
                        sell_run.run_date,
                        sell_run.top_candidates,
                        direction="sell",
                        variant=sell_run.variant,
                        scoring_version=sell_run.scoring_version,
                    )
                except Exception:
                    log.exception("create_outcomes_for_run (sell) failed")

            # 4. Single combined digest.
            try:
                delivery = send_combined_digest(buy_run, sell_run)
                log.info("Combined digest delivery: %s", delivery)
            except Exception:
                log.exception("send_combined_digest failed")

        meta = {
            "buy_status": buy_run.status,
            "buy_top": len(buy_run.top_candidates),
            "sell_status": sell_run.status,
            "sell_top": len(sell_run.top_candidates),
            "shadow_buy": len(buy_shadows),
            "shadow_sell": len(sell_shadows),
        }

        # Heartbeat status: fail only if BOTH sides failed.
        buy_ok = buy_run.status in ("success", "partial")
        sell_ok = sell_run.status in ("success", "partial")
        if not (buy_ok or sell_ok):
            raise RuntimeError(
                f"both pipelines failed: buy={buy_run.status} sell={sell_run.status}"
            )

        return meta

    with cron_run(job_name) as ctx:
        try:
            ctx.metadata.update(_do_both())  # #75 U4-b: was ctx.meta (throwaway)
        except _SuggestionRunInFlight as exc:
            # #76 U5-f: a manual "Run now" is already producing fresh data for a
            # direction; skip this scheduled run rather than double-running.
            log.warning("Skipping both-direction cron run: %s", exc)
            ctx.mark_skipped(f"run_in_flight: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
