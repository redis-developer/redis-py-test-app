#!/usr/bin/env python3
"""Summarize one stats add-on output directory, split by maintenance phase.

The phases are "before", "during" and "after" the maintenance event, or one
"run" phase when there is no event. The event window comes from event.json in
the directory (written by run_scenario_stats.py), or from --event-start and
--event-end as Unix timestamps. Seconds after the app began to stop are left
out, and so are the first --skip-first seconds of the run.

Usage:
    python3 stats_addon/report.py logs/scenarios/<run>.stats
    python3 stats_addon/report.py DIR --event-start 1764770000 --event-end 1764770030
"""

import argparse
import json
from collections import Counter
from pathlib import Path

from stats_addon_hooks import bucket_ms


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            pass  # a line cut short by a kill
    return rows


def percentile(hist: Counter, q: float) -> float | None:
    total = sum(hist.values())
    if not total:
        return None
    rank = q * total
    seen = 0
    for index in sorted(hist):
        seen += hist[index]
        if seen >= rank:
            return round(bucket_ms(index), 3)
    return None


def phase_of(t: float, start: float | None, end: float | None) -> str:
    if start is None:
        return "run"
    if t < start:
        return "before"
    return "during" if t <= end else "after"


def summarize(stats_dir: Path, start, end, skip_first: float) -> dict:
    series = load_jsonl(stats_dir / "timeseries.jsonl")
    events = load_jsonl(stats_dir / "events.jsonl")
    summary_path = stats_dir / "summary.json"
    summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}

    stop_at = next((e["t"] for e in events if e.get("event") == "stop_start"), None)
    counters = sorted((r for r in series if r.get("k") == "c"), key=lambda r: r["t"])
    gauges = [r for r in series if r.get("k") == "g"]
    if not counters:
        return {"error": f"no counter rows in {stats_dir}"}
    first_t = counters[0]["t"] + skip_first

    def keep(t: float) -> bool:
        return t >= first_t and (stop_at is None or t < int(stop_at))

    phases: dict[str, dict] = {}

    def acc(name: str) -> dict:
        return phases.setdefault(
            name,
            {
                "seconds": 0,
                "ops": 0,
                "ok": 0,
                "failed": Counter(),
                "rates": [],
                "lat": Counter(),
                "max_ms": 0.0,
                "recovered": 0,
                "wire_errors": Counter(),
                "retry_failures": Counter(),
                "connects": Counter(),
                "connects_peak_per_sec": 0,
                "connect_failures": Counter(),
                "disconnects": 0,
                "notifications": Counter(),
                "gauges": {},
            },
        )

    failed_seconds = []
    for r in counters:
        if not keep(r["t"]):
            continue
        p = acc(phase_of(r["t"], start, end))
        p["seconds"] += 1
        p["ops"] += r["ops"]
        p["ok"] += r["ok"]
        p["rates"].append(r["ops"])
        p["failed"].update(r["failed"])
        p["lat"].update({int(k): v for k, v in r["lat"].items()})
        p["max_ms"] = max(p["max_ms"], r["max_ms"])
        p["recovered"] += r["recovered"]
        p["wire_errors"].update(r["wire_errors"])
        p["retry_failures"].update(r["retry_failures"])
        p["connects"].update(r["connects"])
        p["connects_peak_per_sec"] = max(
            p["connects_peak_per_sec"], sum(r["connects"].values())
        )
        p["connect_failures"].update(r["connect_failures"])
        p["disconnects"] += r["disconnects"]
        p["notifications"].update(r["notifications"])
        if r["failed"]:
            failed_seconds.append(r["t"])

    gauge_names = (
        "connected",
        "connected_in_use",
        "connected_outside_pools",
        "open_sockets_counter",
        "pool_in_use",
        "maintenance_state",
        "moving_state",
    )
    for g in gauges:
        if not keep(g["t"]):
            continue
        p = acc(phase_of(g["t"], start, end))
        for name in gauge_names:
            lo, hi = p["gauges"].get(name, (g[name], g[name]))
            p["gauges"][name] = (min(lo, g[name]), max(hi, g[name]))

    out_phases = {}
    for name in ("before", "during", "after", "run"):
        p = phases.get(name)
        if p is None:
            continue
        rates = p["rates"]
        connects = sum(p["connects"].values())
        out_phases[name] = {
            "seconds": p["seconds"],
            "ops": p["ops"],
            "failed": sum(p["failed"].values()),
            "failed_by_type": dict(p["failed"]),
            "ops_per_sec_avg": round(p["ops"] / p["seconds"], 1)
            if p["seconds"]
            else None,
            "ops_per_sec_min": min(rates) if rates else None,
            "zero_ops_seconds": sum(1 for x in rates if x == 0),
            "latency_ms": {
                "p50": percentile(p["lat"], 0.50),
                "p99": percentile(p["lat"], 0.99),
                "p999": percentile(p["lat"], 0.999),
                "max": round(p["max_ms"], 3),
            },
            "succeeded_after_wire_error": p["recovered"],
            "wire_errors": dict(p["wire_errors"]),
            "retry_failures_by_caller": dict(p["retry_failures"]),
            "new_connections": connects,
            "new_connections_peak_per_sec": p["connects_peak_per_sec"],
            "new_connections_by_peer": dict(p["connects"]),
            "connect_failures": dict(p["connect_failures"]),
            "disconnects": p["disconnects"],
            "notifications": dict(p["notifications"]),
            "gauges_min_max": {k: list(v) for k, v in p["gauges"].items()},
        }

    notifications = [e for e in events if e.get("event") == "notification"]
    by_type: dict[str, set] = {}
    for n in notifications:
        if start is None or start <= n["t"] <= (end or n["t"]) + 60:
            by_type.setdefault(n["type"], set()).add(n.get("id"))
    handoffs = {
        (n.get("pool"), n.get("id"))
        for n in notifications
        if n["type"] == "NodeMovingNotification" and n.get("pool") is not None
    }

    first_failure = summary.get("first_failure")
    last_failure = summary.get("last_failure")

    def rel(t, ref):
        return round(t - ref, 2) if t is not None and ref is not None else None

    snapshots = summary.get("snapshots", {})
    return {
        "stats_dir": str(stats_dir),
        "redis_py": summary.get("redis_py"),
        "event_window": {"start": start, "end": end},
        "phases": out_phases,
        "failures": {
            "first_relative_to_event_start_s": rel(first_failure, start),
            "last_relative_to_event_end_s": rel(last_failure, end),
            "window_s": rel(last_failure, first_failure),
            "seconds_with_failures": len(failed_seconds),
        },
        "unique_notification_ids_from_event_start": {
            k: len(v) for k, v in sorted(by_type.items())
        },
        "moving_handoffs": len(handoffs),
        "end_of_run": {
            "in_use_after_workers_stopped": snapshots.get("before_close", {}).get(
                "connected_in_use"
            ),
            "connected_after_close": snapshots.get("after_close", {}).get("connected"),
            "open_sockets_counter_after_close": snapshots.get("after_close", {}).get(
                "open_sockets_counter"
            ),
            "connected_peers_after_close": snapshots.get("after_close", {}).get(
                "connected_peers"
            ),
            "finished_by": summary.get("reason"),
        },
        "skipped_hooks": summary.get("skipped_hooks"),
    }


def print_table(report: dict):
    phases = report.get("phases", {})
    if not phases:
        print(json.dumps(report, indent=2))
        return
    rows = [
        ("seconds", lambda p: p["seconds"]),
        ("ops", lambda p: p["ops"]),
        ("failed", lambda p: p["failed"]),
        ("ops/s avg", lambda p: p["ops_per_sec_avg"]),
        ("ops/s min", lambda p: p["ops_per_sec_min"]),
        ("p50 ms", lambda p: p["latency_ms"]["p50"]),
        ("p99 ms", lambda p: p["latency_ms"]["p99"]),
        ("max ms", lambda p: p["latency_ms"]["max"]),
        ("ok after wire error", lambda p: p["succeeded_after_wire_error"]),
        ("wire errors", lambda p: sum(p["wire_errors"].values())),
        ("new connections", lambda p: p["new_connections"]),
        ("new conn peak/s", lambda p: p["new_connections_peak_per_sec"]),
        ("disconnects", lambda p: p["disconnects"]),
        (
            "connected max",
            lambda p: p["gauges_min_max"].get("connected", [None, None])[1],
        ),
        (
            "outside pools max",
            lambda p: p["gauges_min_max"].get("connected_outside_pools", [None, None])[
                1
            ],
        ),
        (
            "maint-state max",
            lambda p: p["gauges_min_max"].get("maintenance_state", [None, None])[1],
        ),
        ("notifications", lambda p: sum(p["notifications"].values())),
    ]
    names = list(phases)
    print(f"{'':22}" + "".join(f"{n:>12}" for n in names))
    for label, get in rows:
        print(f"{label:22}" + "".join(f"{str(get(phases[n])):>12}" for n in names))
    print(json.dumps({k: v for k, v in report.items() if k != "phases"}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("stats_dir", type=Path)
    parser.add_argument("--event-start", type=float)
    parser.add_argument("--event-end", type=float)
    parser.add_argument("--skip-first", type=float, default=3)
    parser.add_argument("--json", action="store_true", help="print JSON only")
    args = parser.parse_args()

    start, end = args.event_start, args.event_end
    event_file = args.stats_dir / "event.json"
    if start is None and event_file.exists():
        event = json.loads(event_file.read_text())
        start, end = event.get("start"), event.get("end")
    report = summarize(args.stats_dir, start, end, args.skip_first)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_table(report)


if __name__ == "__main__":
    main()
