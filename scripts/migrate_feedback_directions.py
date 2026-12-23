"""Migrate legacy shared feedback into per-direction maps (Review F3.1 follow-up).

The pre-per-direction schema stored only the LAST feedback action on a
monitored_stocks doc. Since the pre-fix frontend always submitted direction
"buy", existing shared state is interpreted as buy feedback — never sell.

This migration:
  * is dry-run by default (`--apply` required to write),
  * never creates or overwrites sell state from legacy data,
  * never overwrites existing per-direction maps,
  * leaves the shared fields untouched for compatibility,
  * is idempotent.

Run as a MODULE from the repo root:
    PYTHONPATH=. uv run python -m scripts.migrate_feedback_directions
    PYTHONPATH=. uv run python -m scripts.migrate_feedback_directions --apply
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
log = logging.getLogger("migrate_feedback_directions")

_MAP_FIELDS = (
    "feedback_by_direction",
    "feedback_at_by_direction",
    "feedback_note_by_direction",
    "acted_at_by_direction",
    "passed_at_by_direction",
    "rejected_at_by_direction",
)
_SHARED_TO_MAP = (
    ("acted_at", "acted_at_by_direction"),
    ("passed_at", "passed_at_by_direction"),
    ("rejected_at", "rejected_at_by_direction"),
)


def build_updates(doc: dict) -> dict:
    """Return merged per-direction maps for one legacy doc (pure).

    No changes -> {}. Existing map entries always win. Legacy shared state is
    assigned to `feedback_direction` when present, else "buy" (the historical
    frontend default). No sell values are ever invented.
    """
    action = doc.get("last_feedback_action")
    if not action:
        return {}
    if any(doc.get(field) for field in _MAP_FIELDS):
        return {}

    direction = doc.get("feedback_direction") or "buy"
    updates: dict = {
        "feedback_by_direction": {direction: action},
        "feedback_note_by_direction": {
            direction: doc.get("last_feedback_note") or ""
        },
        "acted_at_by_direction": {},
        "passed_at_by_direction": {},
        "rejected_at_by_direction": {},
    }
    if doc.get("last_feedback_at") is not None:
        updates["feedback_at_by_direction"] = {
            direction: doc["last_feedback_at"]
        }
    else:
        updates["feedback_at_by_direction"] = {}
    for source, target in _SHARED_TO_MAP:
        updates[target] = (
            {direction: doc[source]} if doc.get(source) is not None else {}
        )
    return updates


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write the migrated maps (default: dry-run).",
    )
    args = parser.parse_args()

    from app.db.client import Collections

    changed = 0
    scanned = 0
    coll = Collections.monitored_stocks()
    for doc in coll.find({}):
        scanned += 1
        updates = build_updates(doc)
        if not updates:
            continue
        changed += 1
        direction = next(iter(updates["feedback_by_direction"]))
        action = updates["feedback_by_direction"][direction]
        if args.apply:
            coll.update_one({"isin": doc["isin"]}, {"$set": updates})
        log.info(
            "%s %s direction=%s action=%s",
            "APPLY" if args.apply else "DRY RUN",
            doc["isin"],
            direction,
            action,
        )

    log.info(
        "%s: scanned=%d migrate=%d",
        "APPLIED" if args.apply else "DRY RUN",
        scanned,
        changed,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())