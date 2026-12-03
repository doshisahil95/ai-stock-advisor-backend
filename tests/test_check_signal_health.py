"""Hermetic tests for Phase 14.1 (#94) scripts/check_signal_health.py.

Covers inert-signal detection, never-fired-gate detection across the window,
the no_run / no_health non-anomalies, and shadow-run exclusion. No Atlas.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from scripts.check_signal_health import evaluate_direction

D0 = datetime(2026, 12, 1)


def _run(
    direction: str = "buy",
    *,
    run_date: datetime = D0,
    signal_health: dict | None = None,
    is_shadow: bool = False,
    status: str = "success",
) -> dict:
    doc = {
        "direction": direction,
        "status": status,
        "run_date": run_date,
        "signal_health": signal_health if signal_health is not None else {},
    }
    if is_shadow:
        doc["is_shadow"] = True
    return doc


def _health(inert: list[str] | None = None, gates: dict | None = None) -> dict:
    signals = {
        n: {"inert_reason": "all_missing", "present": 0, "n": 5, "spread": None}
        for n in (inert or [])
    }
    return {"inert_signals": sorted(inert or []), "signals": signals, "gates": gates or {}}


def test_inert_signal_is_anomaly(fake_db):
    fake_db["suggestion_runs"].seed(_run(signal_health=_health(["news_net_sentiment"])))
    r = evaluate_direction("buy")
    assert r["status"] == "anomaly"
    assert "news_net_sentiment" in r["inert_signals"]
    assert any("INERT signal" in a for a in r["anomalies"])


def test_clean_run_is_ok(fake_db):
    fake_db["suggestion_runs"].seed(
        _run(signal_health=_health([], gates={"pe_gate": {"passed": 5, "failed": 1, "skipped": 0, "fired": True}}))
    )
    r = evaluate_direction("buy")
    assert r["status"] == "ok"
    assert r["anomalies"] == []


def test_missing_health_block_is_not_anomaly(fake_db):
    fake_db["suggestion_runs"].seed(_run(signal_health={}))
    r = evaluate_direction("buy")
    assert r["status"] == "no_health"
    assert r["anomalies"] == []


def test_no_run_is_not_anomaly(fake_db):
    r = evaluate_direction("buy")
    assert r["status"] == "no_run"
    assert r["anomalies"] == []


def test_gate_never_fired_across_window_is_anomaly(fake_db):
    for i in range(4):
        fake_db["suggestion_runs"].seed(
            _run(
                run_date=D0 - timedelta(days=7 * i),
                signal_health=_health(
                    [],
                    gates={"earnings_proximity": {"passed": 5, "failed": 0, "skipped": 0, "fired": False}},
                ),
            )
        )
    r = evaluate_direction("buy", min_gate_runs=4)
    assert r["status"] == "anomaly"
    assert "earnings_proximity" in r["dead_gates"]


def test_gate_fired_once_is_not_dead(fake_db):
    for i in range(4):
        fired = i == 2
        fake_db["suggestion_runs"].seed(
            _run(
                run_date=D0 - timedelta(days=7 * i),
                signal_health=_health(
                    [],
                    gates={"earnings_proximity": {"passed": 5, "failed": 1 if fired else 0, "skipped": 0, "fired": fired}},
                ),
            )
        )
    r = evaluate_direction("buy", min_gate_runs=4)
    assert "earnings_proximity" not in r["dead_gates"]


def test_shadow_runs_excluded(fake_db):
    # A shadow run (later) has an inert signal; the champion run (earlier) is
    # clean. The monitor must read the champion, not the shadow.
    fake_db["suggestion_runs"].seed(
        _run(run_date=D0, signal_health=_health([])),
        _run(run_date=D0 + timedelta(days=1), signal_health=_health(["news_net_sentiment"]), is_shadow=True),
    )
    r = evaluate_direction("buy")
    assert r["status"] == "ok"
    assert r["inert_signals"] == []
