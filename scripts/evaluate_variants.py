"""Weekly variant evaluator + promotion gate (Phase 14.1, #93).

For every registered challenger (`scoring_variants` status=="shadow") and each
direction, this reads the forward-scored `suggestion_outcomes` (champion +
challenger, tagged by `variant` in #90/#92) and computes, per return window
(30/60/90/180d):

  * the challenger's own rank IC, mean excess return, hit rate;
  * the champion's equivalents;
  * the PAIRED excess-return diff (challenger - champion on the SAME
    universe/day, paired on (suggested_at date, isin));
  * the bootstrap 95% CI of that paired diff;
  * top-K turnover vs the champion (fraction of the champion's tracked picks
    the challenger dropped).

It writes one `variant_evaluations` doc per (variant, direction) and applies the
PRE-REGISTERED decision rule (Section 12 / master_todo #93):

    promote        when, over >= 12 weeks, the mean paired diff > 0 with the 95%
                   CI excluding zero AND rank IC improves AND turnover is OK.
    retire         a loser EARLY: the 95% CI of the paired diff sits entirely
                   below zero (confidently worse) with enough history. Flips the
                   variant's status to "retired" so it stops being scored.
    keep_shadow    otherwise (keep measuring).
    insufficient_data  too few weeks / paired samples to judge yet.

Promotion is NEVER automatic — the user is the only actor that flips a variant
to champion (#96). Retiring a clear loser IS automatic (the whole point of
"retire losers early"); pass `--no-retire` to disable, or `--dry-run` to skip
evaluation/retirement writes (the operational heartbeat is still recorded).
When a variant is filed it is inert here until it has matured.

Run as a MODULE from the repo root:
    PYTHONPATH=. uv run python -m scripts.evaluate_variants --direction=both
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, timezone

log = logging.getLogger("evaluate_variants")

# ── Pre-registered rule (Section 12 "Accuracy & Experimentation INVARIANTS") ──
# All thresholds live here so the rule is frozen, auditable, and reproducible.
RULE: dict = {
    # The return window the promote/retire decision is judged on (≈13 weeks,
    # matching the ">= 12 weeks" floor; the 30d window is too noisy).
    "decision_window_days": 90,
    # Experiment must have run at least this long before a decision is trusted.
    "min_weeks": 12,
    # Upper bound of the intended window (recorded; not currently enforced as a
    # hard cutoff — a variant that never clears the gate simply keeps measuring).
    "max_weeks": 26,
    # Minimum number of PAIRED observations before a decision is trusted.
    "min_paired_samples": 30,
    "ci_level": 0.95,
    "bootstrap_resamples": 1000,
    # Challenger may drop at most this % of the champion's tracked picks.
    "turnover_max_pct": 60.0,
}

# The variant statuses this evaluator scans (challengers under measurement).
_EVALUATED_STATUSES = ("shadow",)


# ─────────────────────────────────────────────────────────────────────
# Filters
def _direction_filter(direction: str) -> dict:
    """Mirror compute_system_performance: pre-F2 outcomes have no direction."""
    if direction == "buy":
        return {"$or": [{"direction": "buy"}, {"direction": {"$exists": False}}]}
    return {"direction": direction}


def _variant_filter(variant: str) -> dict:
    """Champion = {"variant":"champion"} OR absent (legacy/pre-#90)."""
    if variant == "champion":
        return {"$or": [{"variant": "champion"}, {"variant": {"$exists": False}}]}
    return {"variant": variant}


def _date_key(dt: datetime) -> date:
    """UTC calendar date of a (naive-UTC) suggested_at — the pairing day."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.date()


def _load_outcome_index(direction: str, variant: str) -> dict:
    """{(suggested_at date, isin): outcome doc}, latest-per-key.

    The pairing key is the calendar day + ISIN: the champion and its shadows
    score the SAME universe on the SAME day (one Sunday cron), so a date-level
    key pairs them even though each run has its own microsecond run_date.

    Ambiguity guard: if one variant/day contains multiple distinct
    `suggestion_run_id`s (manual rerun, retry, same-day ad-hoc), that whole day
    is excluded. Mixing those outcomes with another variant's single run would
    pair different universes/runs as if they were the same experiment.
    """
    from app.db.client import Collections

    filt = {"$and": [_direction_filter(direction), _variant_filter(variant)]}
    out: dict = {}
    run_ids_by_day: dict[date, set] = {}
    for o in Collections.suggestion_outcomes().find(filt):
        dt = o.get("suggested_at")
        if dt is None:
            continue
        day = _date_key(dt)
        run_id = o.get("suggestion_run_id")
        if run_id is not None:
            run_ids_by_day.setdefault(day, set()).add(str(run_id))
        key = (day, o["isin"])
        prev = out.get(key)
        if prev is None or (prev.get("suggested_at") or datetime.min) <= dt:
            out[key] = o

    ambiguous_days = {day for day, ids in run_ids_by_day.items() if len(ids) > 1}
    if ambiguous_days:
        log.warning(
            "Excluding %d ambiguous %s day(s) for variant=%s: multiple runs",
            len(ambiguous_days),
            direction,
            variant,
        )
    return {key: value for key, value in out.items() if key[0] not in ambiguous_days}


# ─────────────────────────────────────────────────────────────────────
# Metrics
def _excess(o: dict, window_days: int, flip: bool) -> float | None:
    from app.services.outcome_tracker import _flt

    v = _flt(o.get(f"excess_return_{window_days}d"))
    if v is None:
        return None
    return -v if flip else v


def _score(o: dict) -> float | None:
    from app.services.outcome_tracker import _flt

    return _flt(o.get("suggested_composite_score"))


def _turnover_pct(champ_index: dict, var_index: dict) -> float | None:
    """Mean % of the champion's tracked picks the challenger dropped, per day.

    The set of tracked outcomes for a (variant, day) IS that variant's top-K
    (outcomes are only created for run.top_candidates), so this is the top-K
    pick turnover vs the champion, averaged over days both scored.
    """
    champ_by_day: dict = {}
    for (d, isin) in champ_index:
        champ_by_day.setdefault(d, set()).add(isin)
    var_by_day: dict = {}
    for (d, isin) in var_index:
        var_by_day.setdefault(d, set()).add(isin)
    turnovers: list[float] = []
    for d, cset in champ_by_day.items():
        vset = var_by_day.get(d)
        if not cset or vset is None:
            continue
        turnovers.append(len(cset - vset) / len(cset) * 100)
    from app.services.outcome_tracker import mean

    m = mean(turnovers)
    return round(m, 1) if m is not None else None


def _window_metrics(
    champ_index: dict, var_index: dict, window_days: int, flip: bool
) -> dict:
    from app.services.outcome_tracker import (
        bootstrap_mean_ci,
        hit_rate_pct,
        mean,
        spearman_ic,
    )

    def _paired_values(index: dict) -> tuple[list[float], list[float], list[tuple[float, float]]]:
        excess_vals: list[float] = []
        scores: list[float] = []
        pairs: list[tuple[float, float]] = []
        for key in sorted(index):
            o = index[key]
            ex = _excess(o, window_days, flip)
            if ex is not None:
                excess_vals.append(ex)
                score = _score(o)
                if score is not None:
                    scores.append(score)
                    pairs.append((score, ex))
        return excess_vals, scores, pairs

    champ_vals, _champ_scores, champ_pairs = _paired_values(champ_index)
    var_vals, _var_scores, var_pairs = _paired_values(var_index)

    # Paired diff on the intersection of (day, isin) where BOTH have an outcome.
    # Sorted keys make the fixed-seed bootstrap stable across processes.
    pairs: list[float] = []
    for key in sorted(set(champ_index) & set(var_index)):
        cv = _excess(champ_index[key], window_days, flip)
        vv = _excess(var_index[key], window_days, flip)
        if cv is not None and vv is not None:
            pairs.append(vv - cv)

    var_ic = spearman_ic([p[0] for p in var_pairs], [p[1] for p in var_pairs])
    champ_ic = spearman_ic(
        [p[0] for p in champ_pairs], [p[1] for p in champ_pairs]
    )

    ci_lo, ci_hi = bootstrap_mean_ci(
        pairs,
        n_resamples=RULE["bootstrap_resamples"],
        ci_level=RULE["ci_level"],
    )
    mean_diff = mean(pairs)
    excludes_zero = (
        ci_lo is not None
        and ci_hi is not None
        and (ci_lo > 0 or ci_hi < 0)
    )

    return {
        "paired_samples": len(pairs),
        "variant_samples": len(var_vals),
        "champion_samples": len(champ_vals),
        "variant_rank_ic": round(var_ic, 4) if var_ic is not None else None,
        "champion_rank_ic": round(champ_ic, 4) if champ_ic is not None else None,
        "variant_mean_excess_pct": round(mean(var_vals), 2) if var_vals else None,
        "champion_mean_excess_pct": round(mean(champ_vals), 2) if champ_vals else None,
        "variant_hit_rate_pct": hit_rate_pct(var_vals),
        "champion_hit_rate_pct": hit_rate_pct(champ_vals),
        "mean_paired_diff_pct": round(mean_diff, 4) if mean_diff is not None else None,
        "ci_low_pct": round(ci_lo, 4) if ci_lo is not None else None,
        "ci_high_pct": round(ci_hi, 4) if ci_hi is not None else None,
        "ci_excludes_zero": bool(excludes_zero),
        "turnover_pct": _turnover_pct(champ_index, var_index),
    }


def _weeks_observed(var_index: dict, now: datetime) -> float:
    if not var_index:
        return 0.0
    days = [k[0] for k in var_index]
    earliest = min(days)
    now_date = now.date()
    return round(max(0.0, (now_date - earliest).days / 7.0), 2)


def _live_champion_versions(directions: tuple[str, ...]) -> dict[str, str]:
    """Resolve each direction's live champion version.

    A promoted champion keeps its own slug (e.g. `v5-baseline`), so the old
    `_id == "champion"` lookup would leave this audit field stale after any
    Engine Lab promotion. If corrupt data has multiple champions, choose the
    newest deterministically.
    """
    from app.db.client import Collections

    versions: dict[str, str] = {}
    for direction in directions:
        champs = list(
            Collections.scoring_variants().find(
                {"status": "champion", "direction": direction}
            )
        )
        if not champs:
            continue
        champ = max(
            champs,
            key=lambda d: (
                d.get("updated_at") or datetime.min,
                d.get("_id") == "champion",
            ),
        )
        versions[direction] = (champ.get("config") or {}).get("version", "") or ""
    return versions


# ─────────────────────────────────────────────────────────────────────
# Decision rule (pure — unit-tested directly)
def decide(
    weeks: float,
    win: dict,
    variant_ic: float | None,
    champion_ic: float | None,
    rule: dict = RULE,
) -> tuple[str, list[str]]:
    """Apply the pre-registered rule -> (decision, reasons). Pure function."""
    if weeks < rule["min_weeks"]:
        return "insufficient_data", [
            f"weeks_observed {weeks:.1f} < {rule['min_weeks']}"
        ]
    paired = win.get("paired_samples") or 0
    if paired < rule["min_paired_samples"]:
        return "insufficient_data", [
            f"paired_samples {paired} < {rule['min_paired_samples']}"
        ]

    # Retire losers early: confidently worse (95% CI entirely below zero).
    ci_hi = win.get("ci_high_pct")
    if ci_hi is not None and ci_hi < 0:
        return "retire", [
            f"paired diff 95% CI upper {ci_hi:.3f} < 0 (confidently worse)"
        ]

    reasons: list[str] = []
    mean_diff = win.get("mean_paired_diff_pct")
    ci_lo = win.get("ci_low_pct")
    turnover = win.get("turnover_pct")

    if not (mean_diff is not None and mean_diff > 0):
        reasons.append(f"mean paired diff {mean_diff} not > 0")
    if not (ci_lo is not None and ci_lo > 0):
        reasons.append(f"95% CI lower {ci_lo} does not exclude 0")
    if not (
        variant_ic is not None and champion_ic is not None and variant_ic > champion_ic
    ):
        reasons.append(f"rank IC {variant_ic} did not improve on {champion_ic}")
    if not (turnover is not None and turnover <= rule["turnover_max_pct"]):
        reasons.append(f"turnover {turnover}% > {rule['turnover_max_pct']}%")

    if not reasons:
        return "promote", ["all pre-registered criteria met"]
    return "keep_shadow", reasons


# ─────────────────────────────────────────────────────────────────────
# Evaluation of one variant
def evaluate_variant(
    variant_doc: dict,
    direction: str,
    champion_version: str,
    now: datetime,
    *,
    dry_run: bool = False,
    allow_retire: bool = True,
) -> tuple:
    """Evaluate one challenger; write a variant_evaluations doc (unless dry_run).

    Returns (VariantEvaluation, previous_decision_or_None).
    """
    from app.db.client import Collections
    from app.models._common import utcnow
    from app.models.variant_evaluation import VariantEvaluation

    slug = variant_doc.get("_id")
    var_version = (variant_doc.get("config") or {}).get("version", "") or ""

    champ_index = _load_outcome_index(direction, "champion")
    var_index = _load_outcome_index(direction, slug)

    windows = {
        f"{w}d": _window_metrics(champ_index, var_index, w, flip=(direction == "sell"))
        for w in (30, 60, 90, 180)
    }
    weeks = _weeks_observed(var_index, now)
    dw = f"{RULE['decision_window_days']}d"
    win = windows.get(dw, {})
    decision, reasons = decide(
        weeks, win, win.get("variant_rank_ic"), win.get("champion_rank_ic")
    )

    # Previous decision (before this write) drives the summary-push policy.
    prev_doc = (
        Collections.variant_evaluations()
        .find_one(
            {"variant": slug, "direction": direction},
            sort=[("evaluated_at", -1)],
        )
        if not dry_run
        else None
    )
    prev_decision = prev_doc.get("decision") if prev_doc else None

    evaluation = VariantEvaluation(
        variant=slug,
        direction=direction,
        evaluated_at=now,
        weeks_observed=weeks,
        decision=decision,
        decision_window=dw,
        reasons=reasons,
        windows=windows,
        rule=RULE,
        champion_scoring_version=champion_version,
        variant_scoring_version=var_version,
    )

    log.info(
        "variant=%s direction=%s decision=%s weeks=%.1f paired(90d)=%s "
        "diff=%s ci=[%s,%s] turnover=%s",
        slug,
        direction,
        decision,
        weeks,
        win.get("paired_samples"),
        win.get("mean_paired_diff_pct"),
        win.get("ci_low_pct"),
        win.get("ci_high_pct"),
        win.get("turnover_pct"),
    )

    if not dry_run:
        Collections.variant_evaluations().insert_one(evaluation.to_mongo())
        should_auto_retire = (
            decision == "retire"
            and allow_retire
            and variant_doc.get("direction", "buy") == direction
        )
        if should_auto_retire:
            current = Collections.scoring_variants().find_one(
                {"_id": slug}, {"status": 1}
            )
            if current and current.get("status") == "retired":
                log.info("Variant %s is already retired", slug)
            else:
                result = Collections.scoring_variants().update_one(
                    {"_id": slug, "direction": direction, "status": "shadow"},
                    {"$set": {"status": "retired", "updated_at": utcnow()}},
                )
                if result.matched_count:
                    log.warning(
                        "Retired losing variant %s (direction=%s)", slug, direction
                    )
                else:
                    log.warning(
                        "Retire decision for %s did not match a shadow in direction=%s",
                        slug,
                        direction,
                    )

    return evaluation, prev_decision


# ─────────────────────────────────────────────────────────────────────
def _should_push(rows: list) -> bool:
    """Push a summary only on something actionable or a decision transition."""
    for ev, prev in rows:
        if ev.decision in ("promote", "retire"):
            return True
        if prev is not None and prev != ev.decision:
            return True
    return False


def _summary_message(rows: list) -> str:
    lines: list[str] = []
    for ev, _prev in rows:
        win = ev.windows.get(ev.decision_window, {})
        lines.append(
            f"[{ev.direction}] {ev.variant}: {ev.decision} "
            f"(paired {win.get('paired_samples')}, "
            f"diff {win.get('mean_paired_diff_pct')}%, "
            f"IC {win.get('variant_rank_ic')} vs {win.get('champion_rank_ic')}, "
            f"turnover {win.get('turnover_pct')}%)"
        )
    return "\n".join(lines) if lines else "No shadow variants registered."


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    parser = argparse.ArgumentParser(
        description="Evaluate shadow scoring variants vs the champion (#93).",
    )
    parser.add_argument(
        "--direction",
        choices=("buy", "sell", "both"),
        default="both",
        help="Which side(s) to evaluate.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Compute + print without writing variant_evaluations or mutating "
            "variants. Operational heartbeat metadata is still recorded."
        ),
    )
    parser.add_argument(
        "--no-retire",
        action="store_true",
        help="Do NOT auto-retire a confidently-worse variant (still records the decision).",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Do NOT push a summary (default: push only on an actionable decision/transition).",
    )
    args = parser.parse_args()

    # Late imports: keep --help working without secrets.
    from app.db.client import Collections
    from app.models._common import utcnow
    from app.services.cron_heartbeat_service import cron_run

    directions = ("buy", "sell") if args.direction == "both" else (args.direction,)
    now = utcnow()
    allow_retire = not args.no_retire
    champion_version_by_direction = _live_champion_versions(directions)

    rows: list = []
    with cron_run("evaluate_variants") as hb:
        for direction in directions:
            variants = list(
                Collections.scoring_variants().find(
                    {
                        "status": {"$in": list(_EVALUATED_STATUSES)},
                        "direction": direction,
                    }
                )
            )
            for v in variants:
                ev, prev = evaluate_variant(
                    v,
                    direction,
                    champion_version_by_direction.get(direction, ""),
                    now,
                    dry_run=args.dry_run,
                    allow_retire=allow_retire,
                )
                rows.append((ev, prev))

        counts = {"promote": 0, "retire": 0, "keep_shadow": 0, "insufficient_data": 0}
        for ev, _prev in rows:
            counts[ev.decision] = counts.get(ev.decision, 0) + 1

        hb.metadata.update(
            {
                "evaluated": len(rows),
                "promote": counts["promote"],
                "retire": counts["retire"],
                "keep_shadow": counts["keep_shadow"],
                "insufficient_data": counts["insufficient_data"],
                "dry_run": args.dry_run,
            }
        )

        print("=" * 70)
        print(" Variant evaluation (champion/challenger promotion gate)")
        print("=" * 70)
        for line in _summary_message(rows).splitlines():
            print(f"  {line}")
        print()

        if rows and not args.dry_run and not args.no_notify and _should_push(rows):
            try:
                from app.services.notify import push_public

                push_public(
                    channel="digests",
                    title="Variant evaluation",
                    message=_summary_message(rows),
                    priority="default",
                )
                log.info("Pushed variant-evaluation summary")
            except Exception:
                # Best-effort: a push failure must not fail the cron (the
                # variant_evaluations docs are the durable record).
                log.exception("Failed to push variant-evaluation summary")

    return 0


if __name__ == "__main__":
    sys.exit(main())
