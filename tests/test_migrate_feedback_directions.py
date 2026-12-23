"""Review F3.1 legacy feedback-map migration tests."""

from __future__ import annotations

from datetime import datetime

from scripts.migrate_feedback_directions import build_updates

D0 = datetime(2026, 5, 23, 13, 15, 26)


def _legacy(**overrides):
    doc = {
        "isin": "INE000A01001",
        "status": "rejected",
        "last_feedback_action": "rejected",
        "last_feedback_at": D0,
        "last_feedback_note": "legacy note",
        "rejected_at": D0,
        "acted_at": None,
        "passed_at": None,
    }
    doc.update(overrides)
    return doc


def test_legacy_without_direction_is_buy_only():
    updates = build_updates(_legacy())
    assert updates["feedback_by_direction"] == {"buy": "rejected"}
    assert updates["feedback_at_by_direction"] == {"buy": D0}
    assert updates["feedback_note_by_direction"] == {"buy": "legacy note"}
    assert updates["rejected_at_by_direction"] == {"buy": D0}
    assert updates["acted_at_by_direction"] == {}
    assert updates["passed_at_by_direction"] == {}


def test_explicit_direction_is_preserved():
    updates = build_updates(_legacy(feedback_direction="sell"))
    assert updates["feedback_by_direction"] == {"sell": "rejected"}


def test_existing_maps_are_not_overwritten():
    assert build_updates(
        _legacy(feedback_by_direction={"buy": "acted", "sell": "passed"})
    ) == {}


def test_no_action_is_noop():
    assert build_updates(_legacy(last_feedback_action=None)) == {}