#!/usr/bin/env python3
"""Run maint_scripts/run_scenario.py with the stats add-on loaded in the app.

Takes the same arguments as run_scenario.py and leaves that script unchanged.
It wraps two of its functions:
    start_app  puts this directory on the app's PYTHONPATH and sets
               STATS_ADDON_OUT to <log name>.stats next to the scenario log
    trigger    records the event start and end (Unix time) in event.json

After the scenario, it prints the phase report and appends it to
stats_results.jsonl in the log directory.

Example:
    PYTHONPATH=../redis-py python3 stats_addon/run_scenario_stats.py \
        --db cluster --async --event migrate
"""

import json
import os
import sys
import time
from pathlib import Path

ADDON_DIR = Path(__file__).resolve().parent
APP_DIR = ADDON_DIR.parent
sys.path.insert(0, str(APP_DIR / "maint_scripts"))
sys.path.insert(0, str(ADDON_DIR))

import report  # noqa: E402
import run_scenario  # noqa: E402

_run: dict = {}


def _start_app(orig):
    def start_app(args, endpoint, log_file: Path):
        stats_dir = log_file.with_suffix(".stats")
        stats_dir.mkdir(parents=True, exist_ok=True)
        _run.update(stats_dir=stats_dir, name=log_file.stem, log_dir=log_file.parent)
        saved = {k: os.environ.get(k) for k in ("PYTHONPATH", "STATS_ADDON_OUT")}
        path = os.environ.get("PYTHONPATH")
        os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ADDON_DIR), path]))
        os.environ["STATS_ADDON_OUT"] = str(stats_dir)
        try:
            return orig(args, endpoint, log_file)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    return start_app


def _trigger(orig):
    def trigger(event, *args, **kwargs):
        record = {"event": event, "start": time.time()}
        try:
            return orig(event, *args, **kwargs)
        except Exception as e:
            record["error"] = f"{type(e).__name__}: {e}"
            raise
        finally:
            record["end"] = time.time()
            (_run["stats_dir"] / "event.json").write_text(json.dumps(record))

    return trigger


def main():
    run_scenario.start_app = _start_app(run_scenario.start_app)
    run_scenario.trigger = _trigger(run_scenario.trigger)
    run_scenario.main()

    stats_dir = _run["stats_dir"]
    start = end = None
    event_file = stats_dir / "event.json"
    if event_file.exists():
        event = json.loads(event_file.read_text())
        start, end = event["start"], event["end"]
    result = report.summarize(stats_dir, start, end, skip_first=3)
    result["name"] = _run["name"]
    (stats_dir / "report.json").write_text(json.dumps(result, indent=2))
    with open(_run["log_dir"] / "stats_results.jsonl", "a") as f:
        f.write(json.dumps(result) + "\n")
    print(f"\n[stats] {stats_dir}")
    report.print_table(result)
    sys.exit(check_hooks(stats_dir))


def check_hooks(stats_dir: Path) -> int:
    """Exit status: 1 if the add-on did not load or skipped a hook, else 0.

    A hook is skipped when its redis-py or app method no longer exists, so its
    stats are missing from the run without any other sign.
    """
    summary_file = stats_dir / "summary.json"
    if not summary_file.exists():
        print(f"[stats] FAIL: no summary.json in {stats_dir}, the add-on did not run")
        return 1
    summary = json.loads(summary_file.read_text())
    skipped = summary.get("skipped_hooks") or []
    if skipped or not summary.get("hooks"):
        print(f"[stats] FAIL: hooks not installed: {skipped or 'all'}")
        return 1
    return 0


if __name__ == "__main__":
    main()
