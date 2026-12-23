"""Seed the Phase 14.2 champion + shadow-baseline variants.

Class B (ship-and-monitor): the code default is v6 (volume surge on v5). The
immediately prior config (v5) plus older baselines (v2/v1) are kept as SHADOW
variants so the harness measures each change against the exact config it
replaces on the same universe/day (at most `SHADOW_VARIANTS_MAX=3`).

Promotion-safe and idempotent:
  * Never demotes an existing Engine Lab champion or overwrites its config.
  * If a non-default slug is champion, the default v6 config is seeded as the
    `v6-default` challenger instead of recreating a second champion.
  * Retired variants are never resurrected. Obsolete/extra shadows are retired
    so at most one champion and three shadows remain.

Run as a MODULE from the repo root:
    PYTHONPATH=. uv run python -m scripts.seed_phase14_2_variants --dry-run
    PYTHONPATH=. uv run python -m scripts.seed_phase14_2_variants
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("seed_phase14_2_variants")

DEFAULT_CHAMPION_ID = "champion"
DEFAULT_CHALLENGER_ID = "v6-default"
BASELINE_ORDER = ("v5-baseline", "v2-baseline", "v1-baseline")
# Historical shadow slugs no longer used by the current comparison. The final
# sweep retires every non-selected shadow, so these are documentation of the
# known obsolete set, not a separate one-off migration.
OBSOLETE_SHADOW_IDS = ("v3-baseline", "v4-baseline")


def _variants() -> list[dict]:
    from app.models._common import utcnow
    from app.services.scoring_service import (
        DEFAULT_CONFIG,
        LEGACY_CONFIG_V1,
        LEGACY_CONFIG_V2,
        LEGACY_CONFIG_V5,
    )

    now = utcnow()
    return [
        {
            "_id": DEFAULT_CHAMPION_ID,
            "label": "Live champion (v6: v5 + volume surge)",
            "description": "Phase 14.2 #102 live config. v5 is the shadow baseline.",
            "direction": "buy",
            "config": DEFAULT_CONFIG,
            "feature_flags": {},
            "status": "champion",
            "hypothesis": "Unusual volume (vs 20d average) confirms institutional interest.",
            "expected_effect": "Momentum tilts toward names with elevated participation.",
            "created_at": now,
            "updated_at": now,
        },
        {
            "_id": "v5-baseline",
            "label": "#101 baseline (v5: +volatility/drawdown factors)",
            "description": "The champion after #101. Shadow so the volume-surge signal must prove itself.",
            "direction": "buy",
            "config": LEGACY_CONFIG_V5,
            "feature_flags": {},
            "status": "shadow",
            "hypothesis": "Volume surge improves on the v5 signal set.",
            "expected_effect": "If v6 does not beat this, the volume signal gets dropped.",
            "created_at": now,
            "updated_at": now,
        },
        {
            "_id": "v2-baseline",
            "label": "#98 baseline (v2: +unused fundamentals)",
            "description": "The champion after #98. Shadow so relative strength must prove itself.",
            "direction": "buy",
            "config": LEGACY_CONFIG_V2,
            "feature_flags": {},
            "status": "shadow",
            "hypothesis": "Relative-strength signals improve on the v2 signal set.",
            "expected_effect": "If v3 does not beat this, the relative-strength signals get dropped.",
            "created_at": now,
            "updated_at": now,
        },
        {
            "_id": "v1-baseline",
            "label": "Pre-#98 baseline (v1 signal set)",
            "description": "The champion before #98. Kept as a shadow for reference.",
            "direction": "buy",
            "config": LEGACY_CONFIG_V1,
            "feature_flags": {},
            "status": "shadow",
            "hypothesis": "Adding forward P/E, PEG, profit margin, and beta improves ranking vs the old signal set.",
            "expected_effect": "If v2 does not beat this, the new signals get dropped.",
            "created_at": now,
            "updated_at": now,
        },
    ]


def _default_challenger(now: datetime) -> dict:
    """The code default as a shadow when a non-default slug is live."""
    doc = {**_variants()[0], "_id": DEFAULT_CHALLENGER_ID}
    doc["label"] = "Default config challenger (v6: v5 + volume surge)"
    doc["description"] = (
        "The code default, kept as a shadow because a user-promoted champion "
        "is currently live."
    )
    doc["status"] = "shadow"
    doc["created_at"] = now
    doc["updated_at"] = now
    return doc


def _updated_at(doc: dict) -> datetime:
    return doc.get("updated_at") or datetime.min


def _pick_live_champion(champions: list[dict]) -> dict:
    """Deterministically repair a multi-champion state to the newest champion."""
    return max(
        champions,
        key=lambda d: (_updated_at(d), d.get("_id") == DEFAULT_CHAMPION_ID),
    )


def build_seed_plan(existing: list[dict], now: datetime) -> list[dict]:
    """Return desired writes: `{action: upsert|retire, doc: ...}`.

    Pure so the promotion-safety and shadow-cap rules are directly testable.
    """
    from app.services.suggestion_engine import SHADOW_VARIANTS_MAX

    by_id = {d.get("_id"): d for d in existing}
    champions = [d for d in existing if d.get("status") == "champion"]
    live = _pick_live_champion(champions) if champions else None
    live_id = (live or {}).get("_id", DEFAULT_CHAMPION_ID)
    blocked_from_shadow: set[str] = set()
    plan: list[dict] = []
    planned_retire_ids: set[str] = set()

    # Repair any pre-existing multiple-champion corruption first.
    for champ in champions:
        if champ.get("_id") != live_id:
            blocked_from_shadow.add(champ.get("_id"))
            if champ.get("_id") not in planned_retire_ids:
                plan.append({"action": "retire", "doc": champ})
                planned_retire_ids.add(champ.get("_id"))

    defaults = {d["_id"]: d for d in _variants()}
    if live_id == DEFAULT_CHAMPION_ID:
        plan.append({"action": "upsert", "doc": defaults[DEFAULT_CHAMPION_ID]})
    elif DEFAULT_CHAMPION_ID in by_id:
        # Reserved slug: if a non-default champion is live, `_id=champion` must
        # not remain a second champion (or be revived as one).
        champ_doc = by_id[DEFAULT_CHAMPION_ID]
        if (
            champ_doc.get("status") != "retired"
            and DEFAULT_CHAMPION_ID not in planned_retire_ids
        ):
            plan.append({"action": "retire", "doc": champ_doc})
            planned_retire_ids.add(DEFAULT_CHAMPION_ID)

    candidate_ids: list[str] = []
    if live_id != DEFAULT_CHAMPION_ID:
        candidate_ids.append(DEFAULT_CHALLENGER_ID)
    candidate_ids.extend(BASELINE_ORDER)

    selected: list[str] = []
    for slug in candidate_ids:
        if slug == live_id or slug in blocked_from_shadow:
            continue
        old = by_id.get(slug)
        if old and old.get("status") in ("retired", "promoted", "champion"):
            continue
        if len(selected) >= SHADOW_VARIANTS_MAX:
            break
        selected.append(slug)
        if slug == DEFAULT_CHALLENGER_ID:
            doc = _default_challenger(now)
        else:
            doc = dict(defaults[slug])
        plan.append({"action": "upsert", "doc": doc})

    # Everything else that is still a shadow is retired: obsolete IDs, extras
    # beyond the cap, and the reserved `_id=champion` slug when not live.
    keep = {live_id, *selected}
    for doc in existing:
        if (
            doc.get("status") == "shadow"
            and doc.get("_id") not in keep
            and doc.get("_id") != DEFAULT_CHAMPION_ID
            and doc.get("_id") not in planned_retire_ids
        ):
            plan.append({"action": "retire", "doc": doc})
            planned_retire_ids.add(doc.get("_id"))

    return plan


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    from app.db.client import Collections
    from app.models._common import utcnow

    coll = Collections.scoring_variants()
    existing = list(coll.find({"direction": "buy"}))
    plan = build_seed_plan(existing, utcnow())

    for item in plan:
        action = item["action"]
        doc = item["doc"]
        slug = doc.get("_id")
        if args.dry_run:
            log.info("DRY RUN would %s %s", action, slug)
            continue
        if action == "retire":
            coll.update_one(
                {"_id": slug},
                {"$set": {"status": "retired", "updated_at": utcnow()}},
            )
            log.info("Retired %s", slug)
            continue

        coll.update_one(
            {"_id": slug},
            {
                "$set": {
                    k: v for k, v in doc.items() if k not in ("_id", "created_at")
                },
                "$setOnInsert": {"created_at": doc["created_at"]},
            },
            upsert=True,
        )
        log.info("Upserted %s (status=%s)", slug, doc["status"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
