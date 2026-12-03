"""Signal-liveness monitor (Phase 14.1, #94).

The dead-news signal was INERT for ~3 months (2026-08-11 -> 2026-11-19) because
nothing watched whether the signals were actually varying. This script is that
safety net: after each weekly run (which now records a `signal_health` block on
`suggestion_runs` via `scoring_service.compute_signal_health`), it reads the
latest CHAMPION run per direction and alerts on:

  * any signal that has gone INERT — every raw value missing, or (for a
    continuous signal with enough samples) zero cross-sectional spread; and
  * any hard gate that has NEVER fired (excluded nobody) across the recent
    window of runs.

Alert transport mirrors the F4 cron-health anomaly path: ntfy `errors` channel
+ Resend email (operator-only), raising only when BOTH fail. Silent on healthy.

Run as a MODULE from the repo root:
    PYTHONPATH=. uv run python -m scripts.check_signal_health --direction=both
"""

from __future__ import annotations

import argparse
import logging
import sys

log = logging.getLogger("check_signal_health")

# Champion-run statuses that carry a trustworthy signal_health block.
_GOOD_STATUSES = ("success", "partial")
# How many recent champion runs to scan for "gate never fired".
WINDOW_RUNS = 8
# Minimum runs observed before a never-fired gate is reported (avoids flagging
# on a single quiet week).
MIN_GATE_RUNS = 4


def _champion_filter(direction: str) -> dict:
    return {
        "direction": direction,
        "is_shadow": {"$ne": True},
        "status": {"$in": list(_GOOD_STATUSES)},
    }


def latest_champion_run(direction: str) -> dict | None:
    from app.db.client import Collections

    return Collections.suggestion_runs().find_one(
        _champion_filter(direction), sort=[("run_date", -1)]
    )


def recent_champion_runs(direction: str, n: int = WINDOW_RUNS) -> list[dict]:
    from app.db.client import Collections

    return list(
        Collections.suggestion_runs()
        .find(_champion_filter(direction))
        .sort("run_date", -1)
        .limit(n)
    )


def evaluate_direction(
    direction: str,
    window: int = WINDOW_RUNS,
    min_gate_runs: int = MIN_GATE_RUNS,
) -> dict:
    """Assess one direction. Returns a dict with status + anomalies.

    status: "ok" | "anomaly" | "no_run" | "no_health". `no_run` / `no_health`
    are NOT anomalies (run liveness is F4's job; a pre-#94 run has no block).
    """
    result: dict = {
        "direction": direction,
        "status": "ok",
        "anomalies": [],
        "inert_signals": [],
        "dead_gates": [],
        "run_id": None,
        "run_date": None,
    }
    latest = latest_champion_run(direction)
    if latest is None:
        result["status"] = "no_run"
        return result
    result["run_id"] = str(latest.get("_id"))
    rd = latest.get("run_date")
    result["run_date"] = (
        rd.isoformat() if hasattr(rd, "isoformat") else (str(rd) if rd else None)
    )

    health = latest.get("signal_health") or {}
    if not health:
        # Pre-#94 run (no block yet) — nothing to assess, not an anomaly.
        result["status"] = "no_health"
        return result

    # 1. Inert signals (latest run).
    for name in health.get("inert_signals", []):
        st = (health.get("signals") or {}).get(name, {})
        result["inert_signals"].append(name)
        result["anomalies"].append(
            f"[{direction}] INERT signal {name}: {st.get('inert_reason')} "
            f"(present {st.get('present')}/{st.get('n')}, spread {st.get('spread')})"
        )

    # 2. Gates that never fired across the recent window.
    runs = recent_champion_runs(direction, window)
    gate_runs_seen: dict[str, int] = {}
    gate_fired: dict[str, bool] = {}
    for r in runs:
        gh = (r.get("signal_health") or {}).get("gates", {})
        for gname, gc in gh.items():
            gate_runs_seen[gname] = gate_runs_seen.get(gname, 0) + 1
            if gc.get("fired"):
                gate_fired[gname] = True
    for gname in sorted(gate_runs_seen):
        if gate_runs_seen[gname] >= min_gate_runs and not gate_fired.get(gname):
            result["dead_gates"].append(gname)
            result["anomalies"].append(
                f"[{direction}] gate {gname} never fired across "
                f"{gate_runs_seen[gname]} run(s)"
            )

    if result["anomalies"]:
        result["status"] = "anomaly"
    return result


def _send_alerts(anomalies: list[str]) -> bool:
    """Dual-transport alert (ntfy errors + email). Returns True if either fired.

    Mirrors cron_health_check: a failed push must not block the email leg; we
    only raise (in the caller) when BOTH fail.
    """
    from app.services.notify import email, push_public

    ntfy_ok = False
    try:
        push_public(
            channel="errors",
            title=f"⚠ Signal health: {len(anomalies)} issue(s)",
            message="\n".join(anomalies),
            priority="high",
            tags=["warning", "signal"],
        )
        ntfy_ok = True
        print("✓ Alert published to ntfy (errors channel)")
    except Exception:
        log.exception("Failed to publish signal-health alert to ntfy")

    text_body = (
        f"⚠ Signal health: {len(anomalies)} issue(s)\n\n"
        + "\n".join(f"- {a}" for a in anomalies)
        + "\n\nGenerated by scripts/check_signal_health.py on EC2."
    )
    html_body = (
        f"<h2>⚠ Signal health: {len(anomalies)} issue(s)</h2>"
        "<ul>" + "".join(f"<li>{a}</li>" for a in anomalies) + "</ul>"
        "<p style='color:#666;font-size:12px;'>"
        "Generated by scripts/check_signal_health.py on EC2.</p>"
    )
    email_ok = False
    res = email(
        subject=f"Portfolio Advisor — signal health: {len(anomalies)} issue(s)",
        html=html_body,
        text=text_body,
        include_cc=False,  # operator-only (#83)
    )
    if res.get("ok"):
        email_ok = True
        print(f"✓ Alert email sent: id={res.get('id')}")
    else:
        log.error("Signal-health alert email failed: %s", res.get("error"))
    return ntfy_ok or email_ok


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    parser = argparse.ArgumentParser(
        description="Signal-liveness monitor (#94): alert on inert signals / dead gates.",
    )
    parser.add_argument(
        "--direction", choices=("buy", "sell", "both"), default="both"
    )
    parser.add_argument(
        "--window",
        type=int,
        default=WINDOW_RUNS,
        help="Recent champion runs to scan for never-fired gates.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Write nothing / notify nobody.")
    parser.add_argument("--no-notify", action="store_true", help="Do not send alerts.")
    args = parser.parse_args()

    from app.services.cron_heartbeat_service import cron_run

    directions = ("buy", "sell") if args.direction == "both" else (args.direction,)
    with cron_run("check_signal_health") as hb:
        results = [evaluate_direction(d, window=args.window) for d in directions]
        anomalies = [a for r in results for a in r["anomalies"]]

        hb.metadata.update(
            {
                "directions": {
                    r["direction"]: {
                        "status": r["status"],
                        "inert_signals": r["inert_signals"],
                        "dead_gates": r["dead_gates"],
                    }
                    for r in results
                },
                "anomaly_count": len(anomalies),
                "anomalies": anomalies,
                "dry_run": args.dry_run,
            }
        )

        print("=" * 70)
        print(" Signal health (liveness monitor)")
        print("=" * 70)
        for r in results:
            print(
                f"  [{r['direction']}] status={r['status']} "
                f"inert={r['inert_signals']} dead_gates={r['dead_gates']}"
            )
        print()

        if not anomalies:
            print("✓ No inert signals or never-fired gates.")
            return 0

        print(f"⚠ {len(anomalies)} issue(s):")
        for a in anomalies:
            print(f"  - {a}")

        if not args.dry_run and not args.no_notify:
            if not _send_alerts(anomalies):
                raise RuntimeError(
                    "Both ntfy and email signal-health transports failed; "
                    "see logs for details."
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
