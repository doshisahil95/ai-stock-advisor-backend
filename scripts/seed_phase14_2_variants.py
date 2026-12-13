"""Seed the Phase 14.2 (#98) champion + v1 shadow-baseline variants.

Class B (ship-and-monitor): the live config is DEFAULT_CONFIG (v2, adds the
stored-but-unused fundamentals). The pre-#98 config is kept as a SHADOW
variant so the champion/challenger harness can measure v2 vs v1 on the same
universe/day and decide whether to KEEP the new signals.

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
    from app.services.scoring_service import DEFAULT_CONFIG, LEGACY_CONFIG_V1

    now = utcnow()
    return [
        {
            "_id": "champion",
            "label": "Live champion (v2: +forward P/E, PEG, profit margin, beta)",
            "description": "Phase 14.2 #98 live config. Ship-and-monitor; the v1 baseline is the shadow.",
            "direction": "buy",
            "config": DEFAULT_CONFIG,
            "feature_flags": {},
            "status": "champion",
            "hypothesis": "The stored-but-unused fundamentals (forward P/E, PEG, profit margin, beta) add predictive signal.",
            "expected_effect": "Valuation gets cheaper/forward-looking names; quality gains profitability + risk-tilt.",
            "created_at": now,
            "updated_at": now,
        },
        {
            "_id": "v1-baseline",
            "label": "Pre-#98 baseline (v1 signal set)",
            "description": "The champion before #98. Kept as a shadow so the new signals must prove themselves.",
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
