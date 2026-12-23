"""Hermetic tests for Phase 14.1 (#96) variant HTTP endpoints."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import HTTPException

from app.routers.engine_lab import get_engine_lab
from app.routers.suggestions import (
    list_scoring_variants,
    promote_scoring_variant,
    retire_scoring_variant,
)

D0 = datetime(2026, 12, 1)


def _variant(fake_db, slug, *, status, direction="buy"):
    fake_db["scoring_variants"].seed(
        {
            "_id": slug,
            "status": status,
            "direction": direction,
            "config": {"version": f"v-{slug}"},
            "created_at": D0,
        }
    )


def test_list_variants_endpoint_serializes(fake_db):
    _variant(fake_db, "champ", status="champion")
    _variant(fake_db, "s1", status="shadow")
    fake_db["variant_evaluations"].seed(
        {"variant": "s1", "direction": "buy", "evaluated_at": D0, "decision": "promote"}
    )
    res = list_scoring_variants(direction="buy")
    by = {v["_id"]: v for v in res["variants"]}
    assert by["champ"]["is_champion"] is True
    # datetime serialized to ISO string by _decimal_to_jsonable
    assert isinstance(by["champ"]["created_at"], str)
    assert by["s1"]["latest_evaluation"]["decision"] == "promote"


def test_promote_endpoint_success(fake_db):
    _variant(fake_db, "old", status="champion")
    _variant(fake_db, "new", status="shadow")
    fake_db["variant_evaluations"].seed(
        {"variant": "new", "direction": "buy", "evaluated_at": D0, "decision": "promote"}
    )
    res = promote_scoring_variant("new")
    assert res["status"] == "champion"
    assert fake_db["scoring_variants"].find_one({"_id": "old"})["status"] == "retired"


def test_promote_endpoint_404_and_409(fake_db):
    with pytest.raises(HTTPException) as e404:
        promote_scoring_variant("nope")
    assert e404.value.status_code == 404
    _variant(fake_db, "champ", status="champion")
    with pytest.raises(HTTPException) as e409:
        promote_scoring_variant("champ")
    assert e409.value.status_code == 409
    _variant(fake_db, "uncleared", status="shadow")
    with pytest.raises(HTTPException) as gate:
        promote_scoring_variant("uncleared")
    assert gate.value.status_code == 409
    assert "not cleared" in gate.value.detail


def test_retire_endpoint_success_and_guards(fake_db):
    _variant(fake_db, "s1", status="shadow")
    res = retire_scoring_variant("s1")
    assert res["status"] == "retired"
    with pytest.raises(HTTPException) as e404:
        retire_scoring_variant("nope")
    assert e404.value.status_code == 404
    _variant(fake_db, "champ", status="champion")
    with pytest.raises(HTTPException) as e409:
        retire_scoring_variant("champ")
    assert e409.value.status_code == 409


def test_engine_lab_endpoint(fake_db):
    _variant(fake_db, "champ", status="champion")
    _variant(fake_db, "s1", status="shadow")
    res = get_engine_lab(direction="buy")
    assert res["direction"] == "buy"
    assert res["champion"]["_id"] == "champ"
    assert [v["_id"] for v in res["challengers"]] == ["s1"]
