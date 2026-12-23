"""Manual shadow-variant runner (Phase 14.1, #91).

Builds a FRESH market snapshot per side and scores every registered shadow
variant (`scoring_variants` status="shadow") over it — the SAME code path the
Sunday cron uses, but on demand. LLM-free (no dossiers), no digest; each
challenger is persisted as an is_shadow run and its tagged outcomes are
created for forward scoring.

Run as a module from the repo root:
    PYTHONPATH=. uv run python -m scripts.run_shadow_variants --direction=both

No-op when the registry has no shadow variants (the harness ships inert until a
challenger is filed).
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
log = logging.getLogger("run_shadow_variants")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run registered shadow scoring variants over a fresh snapshot",
    )
    parser.add_argument(
        "--direction",
        choices=("buy", "sell", "both"),
        default="both",
        help="Which side(s) to score shadows for.",
    )
    parser.add_argument(
        "--max",
        type=int,
        default=None,
        help="Max shadow variants per direction (default: SHADOW_VARIANTS_MAX).",
    )
    args = parser.parse_args()

    # Late imports: keep top-of-file fast and let --help work without secrets.
    from app.services.suggestion_engine import (
        SHADOW_VARIANTS_MAX,
        build_buy_snapshot,
        build_sell_snapshot,
        run_shadows_for_direction,
    )

    max_n = args.max or SHADOW_VARIANTS_MAX
    directions = ("buy", "sell") if args.direction == "both" else (args.direction,)

    total = 0
    for direction in directions:
        snapshot = (
            build_buy_snapshot() if direction == "buy" else build_sell_snapshot()
        )
        runs = run_shadows_for_direction(
            direction, snapshot, run_type="manual", max_n=max_n
        )
        total += len(runs)
        log.info("direction=%s shadow runs persisted: %d", direction, len(runs))
        del snapshot

    if total == 0:
        log.info(
            "No shadow variants registered (scoring_variants status='shadow'). "
            "Nothing to do."
        )
    else:
        log.info("✅ %d shadow run(s) persisted", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
