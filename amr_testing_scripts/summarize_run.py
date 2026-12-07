#!/usr/bin/env python3
"""Print one row per app instance of an amr_testing_scripts/run_instances.sh run.

Usage:
    python3 amr_testing_scripts/summarize_run.py <run folder>
    python3 amr_testing_scripts/summarize_run.py logs/runs/20261202_120000

Instance folders are found under <run folder>/standalone/ and
<run folder>/cluster/, directly or in one folder per address variant.

Each row comes from the instance folder:
    summary.json  commands, failures, throughput, latency, reconnections
    exit_code     the app exit code ("running" while the file is missing)
    app.log       WARNING/ERROR line counts, and the maintenance notifications
                  redis-py handled (logged only at DEBUG)

Only the standard library is used.
"""

import json
import re
import sys
from collections import Counter
from pathlib import Path

# "Handling maintenance notification: NodeMigratingNotification(id=18, ..."
NOTIFICATION = re.compile(r"Handling (?:maintenance|SMIGRATED) notification: (\w+)\(")
LEVEL = re.compile(r" - (WARNING|ERROR) - ")

COLUMNS = (
    ("instance", 0),  # sized to the longest instance name
    ("exit", 7),
    ("commands", 10),
    ("failed", 8),
    ("fail%", 6),
    ("ops/s", 9),
    ("p99 ms", 7),
    ("max ms", 8),
    ("reconn", 6),
    ("warn", 6),
    ("error", 6),
)


def scan_log(log_file: Path) -> tuple[Counter, Counter]:
    levels, notifications = Counter(), Counter()
    if not log_file.exists():
        return levels, notifications
    with open(log_file, errors="replace") as f:
        for line in f:
            if m := LEVEL.search(line):
                levels[m.group(1)] += 1
            if m := NOTIFICATION.search(line):
                notifications[m.group(1).removesuffix("Notification")] += 1
    return levels, notifications


def row(run_dir: Path, instance_dir: Path) -> tuple[list[str], Counter]:
    summary_file = instance_dir / "summary.json"
    summary = json.loads(summary_file.read_text()) if summary_file.exists() else {}
    exit_file = instance_dir / "exit_code"
    exit_code = exit_file.read_text().strip() if exit_file.exists() else "running"
    levels, notifications = scan_log(instance_dir / "app.log")

    total = summary.get("total_commands_count")
    failed = summary.get("failed_commands_count")
    fail_pct = f"{100 * failed / total:.2f}" if total and failed is not None else "-"

    def value(key):
        v = summary.get(key)
        return "-" if v is None else f"{v:,}" if isinstance(v, int) else str(v)

    cells = [
        instance_dir.relative_to(run_dir).as_posix(),
        exit_code,
        value("total_commands_count"),
        value("failed_commands_count"),
        fail_pct,
        value("overall_throughput"),
        value("p99_latency_ms"),
        value("max_latency_ms"),
        value("reconnection_count"),
        str(levels["WARNING"]),
        str(levels["ERROR"]),
    ]
    return cells, notifications


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    run_dir = Path(sys.argv[1])
    # run_instances.sh writes command.txt first in every instance folder:
    # <topology>/<instance>/ or <topology>/<address variant>/<instance>/
    instance_dirs = sorted(
        command_file.parent
        for topology in ("standalone", "cluster")
        for pattern in ("*/command.txt", "*/*/command.txt")
        for command_file in (run_dir / topology).glob(pattern)
    )
    if not instance_dirs:
        sys.exit(f"no instance folders under {run_dir}/standalone or {run_dir}/cluster")

    rows = [row(run_dir, instance_dir) for instance_dir in instance_dirs]
    widths = [width for _, width in COLUMNS]
    widths[0] = max(len("instance"), *(len(cells[0]) for cells, _ in rows))

    print(f"\nRun {run_dir}")
    print("  ".join(name.ljust(w) for (name, _), w in zip(COLUMNS, widths)))
    for cells, _ in rows:
        print("  ".join(cell.ljust(w) for cell, w in zip(cells, widths)))

    print("\nMaintenance notifications handled (app.log at DEBUG):")
    for (instance, *_), notifications in rows:
        handled = ", ".join(
            f"{name} x{count}" for name, count in sorted(notifications.items())
        )
        print(f"  {instance}: {handled or 'none'}")


if __name__ == "__main__":
    main()
