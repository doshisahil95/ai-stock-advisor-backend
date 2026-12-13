"""Seed the Phase 14.2 champion + shadow-baseline variants.

Class B (ship-and-monitor): the live config is DEFAULT_CONFIG (v4, adds
risk-adjusted momentum on top of v3). The prior configs (v1/v2/v3) are kept as
SHADOW variants so the harness measures each change against the exact config
it replaces on the same universe/day.

Idempotent (upsert by `_id`). Run as a MODULE from the repo root:
    PYTHONPATH=. uv run python -m scripts.seed_phase14_2_variants --dry-run
    PYTHONPATH=. uv run python -m scripts.seed_phase14_2_variants
"""

from __future__ import annotations

import argparse
import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("seed_phase14_2_variants")


def _variants() -> list[dict]:
    from app.models._common import utcnow
    from app.services.scoring_service import (
        DEFAULT_CONFIG,
        LEGACY_CONFIG_V1,
        LEGACY_CONFIG_V2,
        LEGACY_CONFIG_V3,
    )

    now = utcnow()
    return [
        {
            "_id": "champion",
            "label": "Live champion (v4: v3 + risk-adjusted momentum)",
            "description": "Phase 14.2 #100 live config. v3 is the shadow baseline.",
            "direction": "buy",
            "config": DEFAULT_CONFIG,
            "feature_flags": {},
            "status": "champion",
            "hypothesis": "Penalizing high-volatility movers improves momentum ranking.",
            "expected_effect": "Smoother trends outrank lottery-ticket movers.",
            "created_at": now,
            "updated_at": now,
        },
        {
            "_id": "v3-baseline",
            "label": "#99 baseline (v3: +relative strength)",
            "description": "The champion after #99. Shadow so risk-adjusted momentum must prove itself.",
            "direction": "buy",
            "config": LEGACY_CONFIG_V3,
            "feature_flags": {},
            "status": "shadow",
            "hypothesis": "Risk-adjusted momentum improves on the v3 signal set.",
            "expected_effect": "If v4 does not beat this, the new signal gets dropped.",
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    from app.db.client import Collections

    for doc in _variants():
        if args.dry_run:
            log.info("DRY RUN would upsert %s (status=%s)", doc["_id"], doc["status"])
            continue
        Collections.scoring_variants().update_one(
            {"_id": doc["_id"]},
            {
                "$set": {
                    k: v for k, v in doc.items() if k not in ("_id", "created_at")
                },
                "$setOnInsert": {"created_at": doc["created_at"]},
            },
            upsert=True,
        )
        log.info("Upserted %s (status=%s)", doc["_id"], doc["status"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
