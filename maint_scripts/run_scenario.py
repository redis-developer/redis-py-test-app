#!/usr/bin/env python3
"""Run the test app against the deployed RE cluster through one maintenance event.

The app runs in unlimited mode. After --warmup seconds the event is triggered and
waited for; after --cooldown more seconds the app gets SIGTERM. The app log is then
summarized: throughput per stats interval, client errors by type and phase,
maintenance notification log lines, and the shutdown time.

Examples:
    python3 maint_scripts/run_scenario.py --db standalone --event migrate
    python3 maint_scripts/run_scenario.py --db cluster --async --event failover
    python3 maint_scripts/run_scenario.py --db cluster --event none   # baseline

Set PYTHONPATH to choose the redis-py build the app imports. The database password
is passed to the app through REDIS_PASSWORD, never on the command line.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from fi_client import DB_NAMES, EVENTS, host_port, load_endpoint, trigger

APP_DIR = Path(__file__).resolve().parents[1]
LOG_TIME = "%Y-%m-%d %H:%M:%S,%f"
LINE = re.compile(
    # Thread names can contain spaces, e.g. "Thread-1 (_stats_reporter)"
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) - (\S+) - (\w+) - (.*?) - (.*)$"
)
STATS = re.compile(r"Stats: ([\d,]+) ops")
CLIENT_ERROR = re.compile(
    r"(?:Async )?Redis (?:client|operation) error for (\S+): (\w+) - (.*)"
)
BATCH_ERROR = re.compile(r"Failed to execute (?:async )?(pipeline|transaction): (.*)")
# redis-py logs each handled notification at DEBUG with its class name, e.g.
# "Handling maintenance notification: NodeMigratingNotification(id=18, ...)"
NOTIFICATION = re.compile(r"Handling (?:maintenance|SMIGRATED) notification: (\w+)\(")


def parse_args():
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").strip().splitlines()[0]
    )
    parser.add_argument(
        "--db", default="standalone", help=f"one of {', '.join(DB_NAMES)}"
    )
    parser.add_argument("--event", default="migrate", choices=(*EVENTS, "none"))
    parser.add_argument("--async", dest="async_mode", action="store_true")
    parser.add_argument("--workload-profile", default="basic_rw")
    parser.add_argument("--clients", type=int, default=4)
    parser.add_argument(
        "--workers-per-client",
        type=int,
        default=4,
        help="threads (sync) or coroutines (async) per client",
    )
    parser.add_argument("--warmup", type=float, default=20)
    parser.add_argument("--cooldown", type=float, default=30)
    parser.add_argument(
        "--hold",
        type=float,
        default=20,
        help="node_maintenance only: seconds in maintenance",
    )
    parser.add_argument("--log-dir", default=str(APP_DIR / "logs" / "scenarios"))
    parser.add_argument(
        "app_args",
        nargs=argparse.REMAINDER,
        help="extra 'main.py run' arguments, after '--'",
    )
    return parser.parse_args()


def start_app(args, endpoint, log_file: Path) -> subprocess.Popen:
    host, port = host_port(endpoint)
    workers_flag = (
        "--coroutines-per-client" if args.async_mode else "--threads-per-client"
    )
    cmd = [
        sys.executable,
        "main.py",
        "run",
        "--host",
        host,
        "--port",
        str(port),
        "--cluster-enabled",
        str(args.db == "cluster"),
        "--async-mode",
        str(args.async_mode),
        "--workload-profile",
        args.workload_profile,
        "--clients",
        str(args.clients),
        workers_flag,
        str(args.workers_per_client),
        "--metrics-interval",
        "1",
        # redis-py logs notifications only at DEBUG; a later --log-level overrides
        "--log-level",
        "DEBUG",
        "--log-file",
        str(log_file),
        *[a for a in args.app_args if a != "--"],
    ]
    env = {**os.environ, "REDIS_PASSWORD": endpoint["password"]}
    out = open(log_file.with_suffix(".out"), "w")
    return subprocess.Popen(
        cmd, cwd=APP_DIR, env=env, stdout=out, stderr=subprocess.STDOUT
    )


def stop_app(app: subprocess.Popen) -> float:
    """SIGTERM the app and return how long it took to exit (SIGKILL after 90s)."""
    sent = time.monotonic()
    app.send_signal(signal.SIGTERM)
    try:
        app.wait(timeout=90)
    except subprocess.TimeoutExpired:
        app.kill()
        app.wait()
        return float("inf")
    return time.monotonic() - sent


def phase(
    at: datetime, event_start: datetime | None, event_end: datetime | None
) -> str:
    if event_start is None or at < event_start:
        return "before"
    if at <= event_end:
        return "during"
    return "after"


def summarize(log_file: Path, event_start, event_end, stop_at, exit_seconds) -> dict:
    stats, errors, batch_errors, notifications = [], Counter(), Counter(), Counter()
    first_error = last_error = None
    stopped_at = None
    summary = {}
    for raw in log_file.read_text(errors="replace").splitlines():
        m = LINE.match(raw)
        if not m:
            for key in ("Total Commands", "Successful Commands", "Failed Commands"):
                if raw.startswith(key):
                    summary[key] = int(raw.split(":")[1].replace(",", ""))
            continue
        at = datetime.strptime(m.group(1), LOG_TIME)
        logger, message = m.group(2), m.group(5)
        if (s := STATS.search(message)) and logger == "redis_test":
            stats.append((at, int(s.group(1).replace(",", ""))))
        elif e := CLIENT_ERROR.search(message):
            errors[(phase(at, event_start, event_end), e.group(2))] += 1
            first_error = first_error or at
            last_error = at
        elif b := BATCH_ERROR.search(message):
            batch_errors[(phase(at, event_start, event_end), b.group(2)[:60])] += 1
            first_error = first_error or at
            last_error = at
        elif message == "Load test stopped":
            stopped_at = at
        if logger.startswith("redis.") and (n := NOTIFICATION.search(message)):
            # "before" holds leftovers from earlier tests, delivered on connect
            notifications[f"{phase(at, event_start, event_end)}:{n.group(1)}"] += 1

    # Ops/sec per stats interval, labelled by phase
    rates = {"before": [], "during": [], "after": []}
    for (t0, n0), (t1, n1) in zip(stats, stats[1:]):
        seconds = (t1 - t0).total_seconds()
        if seconds > 0 and t1 <= stop_at:
            rates[phase(t1, event_start, event_end)].append((n1 - n0) / seconds)

    def avg(values):
        return round(sum(values) / len(values), 1) if values else None

    last_10 = rates["after"][-10:]
    return {
        "ops_per_sec_before": avg(rates["before"]),
        "ops_per_sec_during_min": round(min(rates["during"]), 1)
        if rates["during"]
        else None,
        "ops_per_sec_during_avg": avg(rates["during"]),
        "ops_per_sec_after_last10": avg(last_10),
        "zero_throughput_intervals": sum(
            1 for r in rates["during"] + rates["after"] if r == 0
        ),
        "client_errors": {f"{p}:{t}": c for (p, t), c in sorted(errors.items())},
        "batch_errors": {f"{p}:{t}": c for (p, t), c in sorted(batch_errors.items())},
        "error_window_seconds": round((last_error - first_error).total_seconds(), 1)
        if first_error
        else 0,
        "errors_after_event_end_seconds": round(
            (last_error - event_end).total_seconds(), 1
        )
        if last_error and event_end and last_error > event_end
        else 0,
        "notification_log_lines": dict(notifications),
        "summary": summary,
        "stop_to_stopped_seconds": round((stopped_at - stop_at).total_seconds(), 2)
        if stopped_at
        else None,
        "exit_seconds": round(exit_seconds, 1),
    }


def main():
    args = parse_args()
    endpoint = load_endpoint(args.db)
    mode = "async" if args.async_mode else "sync"
    name = f"{datetime.now():%Y%m%d_%H%M%S}_{mode}_{args.db}_{args.event}_{args.workload_profile}"
    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{name}.log"

    print(f"[run] {name}: starting app, log {log_file}", flush=True)
    app = start_app(args, endpoint, log_file)
    event_start = event_end = None
    event_error = None
    try:
        time.sleep(args.warmup)
        if app.poll() is not None:
            raise SystemExit(f"app exited early with {app.returncode}, see {log_file}")
        if args.event != "none":
            event_start = datetime.now()
            try:
                trigger(args.event, endpoint["bdb_id"], hold=args.hold)
            except Exception as e:  # report the run even when the event fails
                event_error = f"{type(e).__name__}: {e}"
                print(f"[run] event failed: {event_error}", flush=True)
            event_end = datetime.now()
        time.sleep(args.cooldown)
    finally:
        stop_at = datetime.now()
        exit_seconds = stop_app(app)

    result = {
        "name": name,
        "event_seconds": round((event_end - event_start).total_seconds(), 1)
        if event_start
        else 0,
        "event_error": event_error,
        "app_returncode": app.returncode,
        **summarize(log_file, event_start, event_end, stop_at, exit_seconds),
    }
    print(json.dumps(result, indent=2), flush=True)
    with open(log_dir / "results.jsonl", "a") as f:
        f.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main()
