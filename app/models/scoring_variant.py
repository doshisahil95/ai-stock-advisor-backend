"""Scoring variants — the champion/challenger registry (Phase 14.1, #90).

One doc per named scoring configuration under test. `_id` is a human-readable
slug (e.g. "champion", "champion-sell", "momentum-heavy"). Mirrors the
monitored_stocks / cron_heartbeats style: a typed model + a Collections
accessor + indexes.

`config` holds a full scoring dict (same shape as
scoring_service.DEFAULT_CONFIG / DEFAULT_SELL_CONFIG) so a variant is
self-describing and reproducible; `feature_flags` is a free-form dict for
toggles that don't live in the weights/gates. The champion is the live config;
challengers are shadows scored on the SAME universe/day and forward-scored via
suggestion_outcomes. Status transitions: shadow -> promoted | retired; the
user is the only operator (#96).

Phase 14.1 scope note: the SHADOW RUNNER (#91) stamps
suggestion_runs.variant with a slug from this registry; the Engine Lab (#96)
lists/edits these docs. #90 ships the registry + run/outcome tagging only —
no CRUD endpoints and no seeding.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from app.models._common import BaseDoc, utcnow
from app.models.suggestion import SuggestionDirection

# champion = the live config; shadow = a challenger under measurement;
# promoted = a shadow that won the gate and became the champion; retired = a
# variant no longer scored (kept for the audit trail).
VariantStatus = Literal["champion", "shadow", "promoted", "retired"]


class ScoringVariant(BaseDoc):
    """One named scoring configuration in the champion/challenger registry."""

    id: str = Field(..., alias="_id", description="Slug, e.g. 'champion'")
    label: str = ""
    description: str = ""
    direction: SuggestionDirection = Field(
        default="buy",
        description="Which side of the book this config scores.",
    )
    config: dict = Field(
        default_factory=dict,
        description="Full scoring config (weights/gates/scoring), reproducible.",
    )
    feature_flags: dict = Field(
        default_factory=dict,
        description="Toggles not expressed in weights/gates (e.g. shadow-only).",
    )
    status: VariantStatus = "shadow"
    hypothesis: str = Field(default="", description="Why this variant should help")
    expected_effect: str = Field(default="", description="What we expect to move")
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
