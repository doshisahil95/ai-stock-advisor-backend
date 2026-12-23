"""Phase 1 seed safety tests: promotion preserved, <=3 shadows, dry-run safe."""

from __future__ import annotations

from datetime import datetime, timedelta

from scripts.seed_phase14_2_variants import (
    BASELINE_ORDER,
    DEFAULT_CHALLENGER_ID,
    _variants,
    build_seed_plan,
)

NOW = datetime(2026, 12, 23, 12, 0, 0)


def _existing(slug, status, *, updated_at=None, config=None):
    return {
        "_id": slug,
        "status": status,
        "direction": "buy",
        "config": config or {"version": f"v-{slug}"},
        "created_at": NOW - timedelta(days=10),
        "updated_at": updated_at or NOW - timedelta(days=1),
    }


def _actions(plan, action=None):
    return [p["doc"]["_id"] for p in plan if action is None or p["action"] == action]


def test_seed_normal_state_one_champion_three_shadows():
    plan = build_seed_plan([], NOW)
    assert _actions(plan) == ["champion", "v5-baseline", "v2-baseline", "v1-baseline"]
    assert all(p["action"] == "upsert" for p in plan)
    assert plan[0]["doc"]["status"] == "champion"
    assert [p["doc"]["status"] for p in plan[1:]] == ["shadow"] * 3


def test_seed_versions_match_each_signal_set():
    docs = {d["_id"]: d for d in _variants()}
    assert docs["champion"]["config"]["signal_set"] == "v6"
    assert docs["champion"]["config"]["version"] == "6.0.0-phase14.2"
    assert docs["v5-baseline"]["config"]["signal_set"] == "v5"
    assert docs["v2-baseline"]["config"]["signal_set"] == "v2"
    assert "signal_set" not in docs["v1-baseline"]["config"]


def test_seed_preserves_user_promoted_champion_and_caps_shadows():
    promoted = _existing(
        "v5-baseline", "champion", updated_at=NOW - timedelta(hours=1)
    )
    old_champion = _existing(
        "champion", "champion", updated_at=NOW - timedelta(days=2)
    )
    extra = _existing("custom-extra", "shadow")
    plan = build_seed_plan([promoted, old_champion, extra], NOW)

    assert _actions(plan, "upsert") == [
        DEFAULT_CHALLENGER_ID,
        "v2-baseline",
        "v1-baseline",
    ]
    assert _actions(plan, "retire") == ["champion", "custom-extra"]
    assert all(p["doc"]["_id"] != "v5-baseline" for p in plan)


def test_seed_does_not_resurrect_retired_baselines():
    existing = [
        _existing("champion", "champion"),
        _existing("v3-baseline", "retired"),
        _existing("v5-baseline", "retired"),
        _existing("v2-baseline", "shadow"),
        _existing("v1-baseline", "shadow"),
    ]
    plan = build_seed_plan(existing, NOW)
    assert "v5-baseline" not in _actions(plan)
    assert "v3-baseline" not in _actions(plan)
    assert set(_actions(plan, "upsert")) == {"champion", "v2-baseline", "v1-baseline"}


def test_seed_retires_extra_shadows_deterministically():
    existing = [
        _existing("champion", "champion"),
        _existing("v5-baseline", "shadow"),
        _existing("v2-baseline", "shadow"),
        _existing("v1-baseline", "shadow"),
        _existing("aaa-extra", "shadow"),
    ]
    plan = build_seed_plan(existing, NOW)
    assert _actions(plan, "retire") == ["aaa-extra"]
    assert len([p for p in plan if p["action"] == "upsert"][
        1:
    ]) == len(BASELINE_ORDER)


def test_seed_dry_run_writes_nothing(fake_db, monkeypatch, caplog):
    import logging

    from scripts import seed_phase14_2_variants as seed

    fake_db["scoring_variants"].seed(
        _existing("v5-baseline", "champion"),
        _existing("champion", "champion"),
    )
    monkeypatch.setattr(seed.sys, "argv", ["seed", "--dry-run"])
    with caplog.at_level(logging.INFO):
        assert seed.main() == 0
    assert "DRY RUN" in caplog.text
    # No status mutation in dry-run.
    assert fake_db["scoring_variants"].find_one({"_id": "v5-baseline"})["status"] == "champion"
    assert fake_db["scoring_variants"].find_one({"_id": "champion"})["status"] == "champion"
