from datetime import datetime

from bson import ObjectId

from app.routers.suggestions import SuggestionFeedback, submit_feedback
from app.services import monitored_stocks_audit_service

ISIN = "INE000A01001"


def test_audit_written_before_apply(fake_db, monkeypatch):
    order: list[str] = []
    captured: dict = {}

    def rec_log(**kwargs):
        order.append("audit")
        captured.update(kwargs)
        return ObjectId()

    monkeypatch.setattr(monitored_stocks_audit_service, "log_change", rec_log)

    ms = fake_db["monitored_stocks"]
    orig_update = ms.update_one

    def rec_update(*args, **kwargs):
        order.append("apply")
        return orig_update(*args, **kwargs)

    monkeypatch.setattr(ms, "update_one", rec_update)

    out = submit_feedback(SuggestionFeedback(action="acted"), isin=ISIN)

    # F10 write-before-apply: the audit row lands BEFORE the state mutation.
    assert order == ["audit", "apply"]
    assert captured["previous_status"] is None
    assert captured["new_status"] == "tracking"
    assert captured["action"] == "acted"
    assert out["status"] == "tracking"
    assert out["previous_status"] is None


def test_previous_status_captured(fake_db, monkeypatch):
    monkeypatch.setattr(
        monitored_stocks_audit_service, "log_change", lambda **k: ObjectId()
    )
    fake_db["monitored_stocks"].seed(
        {"isin": ISIN, "status": "rejected", "added_by": "user_explicit"}
    )

    out = submit_feedback(SuggestionFeedback(action="acted"), isin=ISIN)

    assert out["previous_status"] == "rejected"
    assert out["status"] == "tracking"


def test_action_status_mapping(fake_db, monkeypatch):
    monkeypatch.setattr(
        monitored_stocks_audit_service, "log_change", lambda **k: ObjectId()
    )
    for action, expected in [("passed", "passed"), ("rejected", "rejected")]:
        fake_db["monitored_stocks"]._docs.clear()
        out = submit_feedback(SuggestionFeedback(action=action), isin=ISIN)
        assert out["status"] == expected


def test_feedback_state_is_independent_per_direction(fake_db, monkeypatch):
    monkeypatch.setattr(
        monitored_stocks_audit_service, "log_change", lambda **k: ObjectId()
    )
    # Buy rejection first.
    submit_feedback(
        SuggestionFeedback(action="rejected", note="buy no", direction="buy"),
        isin=ISIN,
    )
    # Sell action must not overwrite buy's rejected state.
    submit_feedback(
        SuggestionFeedback(action="acted", note="sell trim", direction="sell"),
        isin=ISIN,
    )
    doc = fake_db["monitored_stocks"].find_one({"isin": ISIN})
    assert doc["feedback_by_direction"] == {"buy": "rejected", "sell": "acted"}
    assert doc["feedback_note_by_direction"] == {
        "buy": "buy no",
        "sell": "sell trim",
    }
    assert doc["rejected_at_by_direction"]["buy"] is not None
    assert doc["acted_at_by_direction"]["sell"] is not None
    # Shared compatibility fields reflect the latest write, but per-direction
    # maps retain both decisions.
    assert doc["feedback_direction"] == "sell"
    assert doc["last_feedback_action"] == "acted"


def test_feedback_relabels_champion_not_later_shadow_outcome(fake_db, monkeypatch):
    monkeypatch.setattr(
        monitored_stocks_audit_service, "log_change", lambda **k: ObjectId()
    )
    fake_db["suggestion_outcomes"].seed(
        {
            "_id": ObjectId(),
            "isin": ISIN,
            "direction": "buy",
            "variant": "champion",
            "tracking_status": "open",
            "suggested_at": datetime(2026, 12, 1),
        },
        {
            "_id": ObjectId(),
            "isin": ISIN,
            "direction": "buy",
            "variant": "v5-baseline",
            "tracking_status": "open",
            "suggested_at": datetime(2026, 12, 1, 0, 1),
        },
    )
    out = submit_feedback(
        SuggestionFeedback(action="rejected", direction="buy"), isin=ISIN
    )
    champ = fake_db["suggestion_outcomes"].find_one({"variant": "champion"})
    shadow = fake_db["suggestion_outcomes"].find_one({"variant": "v5-baseline"})
    assert champ["tracking_status"] == "rejected"
    assert shadow["tracking_status"] == "open"
