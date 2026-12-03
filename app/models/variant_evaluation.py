"""Variant evaluations — the champion/challenger promotion-gate record (#93).

One doc per (variant, direction) per weekly evaluation run, written by
`scripts/evaluate_variants.py`. It records, per return window (30/60/90/180d),
the challenger's rank IC, mean excess, hit rate, the PAIRED excess-return diff
vs the champion (same universe/day), the bootstrap 95% CI of that paired diff,
and the top-K turnover vs champion — plus the pre-registered decision
(promote / keep_shadow / retire / insufficient_data).

This is the measurement artifact the Engine Lab (#96) reads and the record of
WHY a variant was promoted or retired. Mirrors the scoring_variants /
cron_heartbeats style: a typed model + a Collections accessor + indexes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from app.models._common import BaseDoc, PyObjectId, utcnow
from app.models.suggestion import SuggestionDirection

# The pre-registered gate outcome for one variant on one evaluation run.
#   promote         — the challenger beat the champion per the rule; the user
#                     promotes it (#96 is the only actor that flips status).
#   retire          — the challenger is confidently WORSE (CI entirely below 0
#                     with enough history) -> retired early to stop scoring it.
#   keep_shadow     — not enough evidence either way; keep measuring.
#   insufficient_data — too few weeks / paired samples to judge yet.
EvaluationDecision = Literal["promote", "retire", "keep_shadow", "insufficient_data"]


class VariantEvaluation(BaseDoc):
    """One weekly evaluation of one challenger vs the champion (#93)."""

    id: PyObjectId | None = Field(default=None, alias="_id")

    variant: str = Field(..., description="Challenger slug from scoring_variants")
    direction: SuggestionDirection = Field(default="buy")
    evaluated_at: datetime = Field(default_factory=utcnow)

    # History depth: weeks between the variant's earliest tracked outcome and now.
    weeks_observed: float = 0.0

    # Pre-registered decision + the reasons that produced it (audit trail).
    decision: EvaluationDecision = "insufficient_data"
    decision_window: str = Field(
        default="90d", description="Return window the decision was judged on."
    )
    reasons: list[str] = Field(default_factory=list)

    # Per-window metrics: {"30d": {...}, "60d": {...}, "90d": {...}, "180d": {...}}.
    # Each value carries paired_samples, variant/champion samples + rank_ic +
    # mean_excess_pct + hit_rate_pct, mean_paired_diff_pct, ci_low_pct,
    # ci_high_pct, ci_excludes_zero, turnover_pct.
    windows: dict = Field(default_factory=dict)

    # The rule thresholds actually applied (frozen for reproducibility).
    rule: dict = Field(default_factory=dict)

    champion_scoring_version: str = ""
    variant_scoring_version: str = ""

    created_at: datetime = Field(default_factory=utcnow)
