"""Hermetic tests for Phase 14.1 (#96) variant_service + champion-config wiring."""

from __future__ import annotations

from datetime import datetime

import pytest

import app.services.suggestion_engine as se
from app.services.scoring_service import DEFAULT_CONFIG
from app.services.variant_service import (
    VariantConflict,
    VariantNotFound,
    engine_lab_summary,
    list_variants,
    load_champion_config,
    promote_variant,
    retire_variant,
)

D0 = datetime(2026, 12, 1)


def _variant(fake_db, slug, *, status, direction="buy", config=None, created=D0):
    fake_db["scoring_variants"].seed(
        {
            "_id": slug,
            "status": status,
            "direction": direction,
            "config": config if config is not None else {"version": f"v-{slug}"},
            "created_at": created,
        }
    )


# ── load_champion_config ────────────────────────────────────────────────


def test_load_champion_config_none_when_no_champion(fake_db):
    assert load_champion_config("buy") is None
    _variant(fake_db, "s1", status="shadow")
    assert load_champion_config("buy") is None


def test_load_champion_config_returns_champion_config(fake_db):
    _variant(fake_db, "champ", status="champion", config={"version": "v-champ"})
    assert load_champion_config("buy") == {"version": "v-champ"}


def test_load_champion_config_ignores_other_direction(fake_db):
    _variant(fake_db, "champ-sell", status="champion", direction="sell")
    assert load_champion_config("buy") is None


# ── list_variants / engine_lab_summary ──────────────────────────────────


def test_list_variants_includes_latest_evaluation_and_champion_flag(fake_db):
    _variant(fake_db, "champ", status="champion")
    _variant(fake_db, "s1", status="shadow")
    fake_db["variant_evaluations"].seed(
        {"variant": "s1", "direction": "buy", "evaluated_at": D0, "decision": "promote"}
    )
    variants = {v["_id"]: v for v in list_variants("buy")}
    assert variants["champ"]["is_champion"] is True
    assert variants["champ"]["latest_evaluation"] is None
    assert variants["s1"]["latest_evaluation"]["decision"] == "promote"
    assert variants["s1"]["is_champion"] is False


def test_engine_lab_summary_groups_and_recommends(fake_db):
    _variant(fake_db, "champ", status="champion")
    _variant(fake_db, "s1", status="shadow")
    _variant(fake_db, "r1", status="retired")
    fake_db["variant_evaluations"].seed(
        {"variant": "s1", "direction": "buy", "evaluated_at": D0, "decision": "promote"}
    )
    s = engine_lab_summary("buy")
    assert s["champion"]["_id"] == "champ"
    assert [v["_id"] for v in s["challengers"]] == ["s1"]
    assert [v["_id"] for v in s["retired"]] == ["r1"]
    assert s["recommended_promotions"] == ["s1"]


# ── promote / retire ────────────────────────────────────────────────────


def test_promote_flips_and_demotes_old_champion(fake_db):
    _variant(fake_db, "old", status="champion")
    _variant(fake_db, "new", status="shadow")
    fake_db["variant_evaluations"].seed(
        {"variant": "new", "direction": "buy", "evaluated_at": D0, "decision": "promote"}
    )
    res = promote_variant("new")
    assert res["status"] == "champion"
    assert fake_db["scoring_variants"].find_one({"_id": "new"})["status"] == "champion"
    assert fake_db["scoring_variants"].find_one({"_id": "old"})["status"] == "retired"
    # the engine now resolves the new champion's config
    assert load_champion_config("buy") == {"version": "v-new"}


def test_promote_requires_gate_clearance(fake_db):
    _variant(fake_db, "s1", status="shadow")
    with pytest.raises(VariantConflict, match="not cleared"):
        promote_variant("s1")
    fake_db["variant_evaluations"].seed(
        {"variant": "s1", "direction": "buy", "evaluated_at": D0, "decision": "keep_shadow"}
    )
    with pytest.raises(VariantConflict, match="not cleared"):
        promote_variant("s1")


def test_promote_errors(fake_db):
    with pytest.raises(VariantNotFound):
        promote_variant("nope")
    _variant(fake_db, "champ", status="champion")
    with pytest.raises(VariantConflict):
        promote_variant("champ")
    _variant(fake_db, "dead", status="retired")
    with pytest.raises(VariantConflict):
        promote_variant("dead")


def test_retire_flips_and_guards_champion(fake_db):
    _variant(fake_db, "s1", status="shadow")
    res = retire_variant("s1")
    assert res["status"] == "retired"
    assert fake_db["scoring_variants"].find_one({"_id": "s1"})["status"] == "retired"

    _variant(fake_db, "champ", status="champion")
    with pytest.raises(VariantConflict):
        retire_variant("champ")
    _variant(fake_db, "dead", status="retired")
    with pytest.raises(VariantConflict):
        retire_variant("dead")
    with pytest.raises(VariantNotFound):
        retire_variant("nope")


# ── engine champion-config wiring ───────────────────────────────────────


def test_run_suggestions_uses_champion_config(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(
        se, "load_champion_config", lambda d: {"version": "champ-x", "top_k": 5}
    )
    monkeypatch.setattr(
        se, "_run_buy_pipeline", lambda **kw: captured.update(kw) or "RUN"
    )
    monkeypatch.setattr(
        se, "_run_sell_pipeline", lambda **kw: captured.update(kw) or "RUN"
    )
    se.run_suggestions(direction="buy")
    assert captured["config"]["version"] == "champ-x"
    se.run_suggestions(direction="sell")
    assert captured["config"]["version"] == "champ-x"


def test_run_suggestions_falls_back_to_default(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(se, "load_champion_config", lambda d: None)
    monkeypatch.setattr(
        se, "_run_buy_pipeline", lambda **kw: captured.update(kw) or "RUN"
    )
    se.run_suggestions(direction="buy")
    assert captured["config"]["version"] == DEFAULT_CONFIG["version"]
