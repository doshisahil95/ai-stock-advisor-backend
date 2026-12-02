"""Hermetic tests for the scoring-variant registry model (Phase 14.1, #90).

Pure Pydantic validation + to_mongo round-trip — no Atlas, no network.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.models.scoring_variant import ScoringVariant


def test_scoring_variant_round_trips_with_slug_id():
    v = ScoringVariant(
        _id="momentum-heavy",
        label="Momentum heavy",
        direction="buy",
        config={"weights": {"momentum": 0.5}},
        feature_flags={"shadow_only": True},
        status="shadow",
        hypothesis="Momentum predicts better than value in this universe",
    )
    doc = v.to_mongo()
    assert doc["_id"] == "momentum-heavy"
    assert doc["direction"] == "buy"
    assert doc["status"] == "shadow"
    assert doc["config"]["weights"]["momentum"] == 0.5
    assert doc["feature_flags"]["shadow_only"] is True


def test_scoring_variant_defaults():
    v = ScoringVariant(_id="champion")
    assert v.status == "shadow"
    assert v.direction == "buy"
    assert v.config == {}
    assert v.feature_flags == {}
    assert v.label == ""
    assert v.hypothesis == ""


def test_scoring_variant_rejects_bad_status():
    with pytest.raises(ValidationError):
        ScoringVariant(_id="x", status="nonsense")


def test_scoring_variant_rejects_bad_direction():
    with pytest.raises(ValidationError):
        ScoringVariant(_id="x", direction="sideways")
