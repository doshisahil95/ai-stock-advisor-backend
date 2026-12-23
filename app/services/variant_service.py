"""Scoring-variant registry operations + Engine Lab reads (Phase 14.1, #96).

The champion/challenger registry (#90) and its weekly evaluations (#93) are
read/written here so the HTTP layer stays thin. Promotion is the user's TRUST
action: it makes a proven shadow the LIVE champion — the engine loads the
champion config from the registry (`load_champion_config`), falling back to the
code defaults when no champion is filed, so live behavior is unchanged until the
first promotion.

Known limitation (documented, not a bug): once a variant is promoted, the
champion run is still tagged `variant="champion"`, so the `variant="champion"`
performance baseline spans the config change. The per-run `scoring_version`
records which config produced each run/outcome — segment on it if you need a
clean before/after.
"""

from __future__ import annotations

import logging

from app.db.client import Collections
from app.models._common import utcnow

log = logging.getLogger(__name__)


class VariantNotFound(Exception):
    """No scoring_variants doc with that slug."""


class VariantConflict(Exception):
    """The requested status transition is not allowed."""


def load_champion_config(direction: str) -> dict | None:
    """The live champion scoring config for a direction, or None.

    Reads scoring_variants where status=="champion" AND direction matches and
    returns its non-empty `config` dict; None when no champion is filed (so the
    engine falls back to DEFAULT_CONFIG / DEFAULT_SELL_CONFIG — unchanged).
    """
    doc = Collections.scoring_variants().find_one(
        {"status": "champion", "direction": direction}
    )
    if not doc:
        return None
    cfg = doc.get("config") or {}
    return cfg or None


def _latest_evaluation(slug: str, direction: str) -> dict | None:
    return Collections.variant_evaluations().find_one(
        {"variant": slug, "direction": direction},
        sort=[("evaluated_at", -1)],
    )


def list_variants(direction: str | None = None) -> list[dict]:
    """Every registry variant (newest first) with its latest evaluation.

    Each returned dict is the raw variant doc plus `latest_evaluation` (the
    most recent variant_evaluations doc for that (slug, direction), or None)
    and `is_champion`.
    """
    query: dict = {}
    if direction is not None:
        query["direction"] = direction
    out: list[dict] = []
    for v in Collections.scoring_variants().find(query).sort("created_at", -1):
        slug = v.get("_id")
        d = v.get("direction", "buy")
        out.append(
            {
                **v,
                "latest_evaluation": _latest_evaluation(slug, d),
                "is_champion": v.get("status") == "champion",
            }
        )
    return out


def promote_variant(slug: str) -> dict:
    """Promote a GATE-CLEARED shadow to live champion (user-only trust action).

    Requires the latest evaluation for the exact (variant, direction) to have
    decision == "promote". No evaluation, a stale non-promote decision, or a
    retired/missing variant returns conflict. Demotes the current champion for
    the same direction to "retired" and sets the target to "champion". The
    evaluator NEVER calls this path — promotion is never automatic.
    """
    variant = Collections.scoring_variants().find_one({"_id": slug})
    if not variant:
        raise VariantNotFound(slug)
    status = variant.get("status")
    if status == "champion":
        raise VariantConflict("variant is already the champion")
    if status == "retired":
        raise VariantConflict("cannot promote a retired variant")
    if status != "shadow":
        raise VariantConflict("only a shadow variant can be promoted")

    direction = variant.get("direction", "buy")
    latest = _latest_evaluation(slug, direction)
    decision = (latest or {}).get("decision")
    if decision != "promote":
        raise VariantConflict(
            "variant has not cleared the promotion gate "
            f"(latest decision={decision or 'none'})"
        )

    now = utcnow()
    # At most one champion per direction (registry invariant).
    Collections.scoring_variants().update_one(
        {"status": "champion", "direction": direction},
        {"$set": {"status": "retired", "updated_at": now}},
    )
    Collections.scoring_variants().update_one(
        {"_id": slug}, {"$set": {"status": "champion", "updated_at": now}}
    )
    log.warning(
        "Promoted variant %s to champion (direction=%s) — the live engine uses "
        "its config on the next run",
        slug,
        direction,
    )
    return {
        "slug": slug,
        "status": "champion",
        "direction": direction,
        "promoted_at": now.isoformat(),
    }


def retire_variant(slug: str) -> dict:
    """Retire a variant so it stops being scored. The champion cannot be retired."""
    variant = Collections.scoring_variants().find_one({"_id": slug})
    if not variant:
        raise VariantNotFound(slug)
    status = variant.get("status")
    if status == "retired":
        raise VariantConflict("variant is already retired")
    if status == "champion":
        raise VariantConflict("cannot retire the champion; promote another first")

    now = utcnow()
    Collections.scoring_variants().update_one(
        {"_id": slug}, {"$set": {"status": "retired", "updated_at": now}}
    )
    log.info("Retired variant %s (direction=%s)", slug, variant.get("direction"))
    return {
        "slug": slug,
        "status": "retired",
        "direction": variant.get("direction", "buy"),
        "retired_at": now.isoformat(),
    }


def engine_lab_summary(direction: str) -> dict:
    """Champion + challengers + retired, each with its latest evaluation.

    `recommended_promotions` lists the challenger slugs whose latest evaluation
    decision is "promote" (the pre-registered gate fired).
    """
    variants = list_variants(direction)
    champion = next((v for v in variants if v.get("is_champion")), None)
    challengers = [v for v in variants if v.get("status") == "shadow"]
    retired = [v for v in variants if v.get("status") == "retired"]
    recommended = [
        v.get("_id")
        for v in challengers
        if (v.get("latest_evaluation") or {}).get("decision") == "promote"
    ]
    return {
        "direction": direction,
        "champion": champion,
        "challengers": challengers,
        "retired": retired,
        "recommended_promotions": recommended,
        "variants": variants,
    }
