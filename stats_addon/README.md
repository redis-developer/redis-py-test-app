# Stats add-on

Collects the stats the test app does not record, without changing the app. It patches redis-py and two app modules at import time. Each wrapper calls the original and records what happened.

## What it records

Per second (`timeseries.jsonl`, rows with `"k": "c"`):

- operations, failures by exception type, and a latency histogram (2% buckets, no sample cap);
- operations that succeeded after an error on the wire, such as a retried timeout or a MOVED;
- errors on the wire by type: `ConnectionError`, `TimeoutError`, `MovedError`, `AskError` and others;
- failed attempts handled by `Retry.call_with_retry`, by caller (for example `Redis._execute_command`);
- new sockets by peer address, connect failures, and closed sockets;
- maintenance notifications by type.

Each sample (`timeseries.jsonl`, rows with `"k": "g"`, every `STATS_ADDON_SAMPLE_INTERVAL` seconds):

- connected sockets in total, in use and idle;
- connected sockets that are in no pool;
- connections in the `MAINTENANCE` (relaxed timeout) and `MOVING` states;
- the opened-minus-closed socket counter.

Events (`events.jsonl`): every maintenance notification with its handler, id, peer and pool, the app lifecycle, and three snapshots:

- `at_stop` - when the app starts to stop;
- `before_close` - after the workers stopped; anything in use here is stuck;
- `after_close` - after the clients closed; anything connected here is leaked.

`summary.json` has the totals, the hooks that were installed or skipped, and the redis-py build.

## Running it

With the scenario driver (same arguments as `maint_scripts/run_scenario.py`):

```
PYTHONPATH=../redis-py python3 stats_addon/run_scenario_stats.py --db standalone --event migrate
PYTHONPATH=../redis-py python3 stats_addon/run_scenario_stats.py --db cluster --async --event failover
PYTHONPATH=../redis-py python3 stats_addon/run_scenario_stats.py --db standalone --event migrate -- --maintenance-notifications-enabled false
```

Use the app's virtualenv Python. The output goes to `logs/scenarios/<run>.stats/`, the phase report to `report.json` in that directory, and one line per run to `logs/scenarios/stats_results.jsonl`.

The script exits with status 1 when the add-on did not load, or when a hook was skipped because its method is missing in the redis-py build or the app. The run's stats are then incomplete.

With the app alone:

```
PYTHONPATH=stats_addon:../redis-py STATS_ADDON_OUT=logs/stats/run1 python3 main.py run ...
python3 stats_addon/report.py logs/stats/run1 --event-start <unix> --event-end <unix>
```

Use one `STATS_ADDON_OUT` directory per app process. Set `STATS_ADDON_REDIS_OTEL=1` to also turn on redis-py's own OTel metrics. They are exported through the app's OTLP setup, so they need `--otel-endpoint`.

## Limits

- The hooks patch redis-py internals: `AbstractConnection` methods, the pool constructors and the maintenance handlers. A hook whose method does not exist is skipped and listed in `skipped_hooks`, and `run_scenario_stats.py` then fails. Hooks for modules that a run never imports are not installed and do not count as skipped. For example, redis-py 7.1.1 has no async maintenance handlers.
- For pipelines, "succeeded after an error on the wire" counts once per pipeline, not once per queued command.
- The event window is the time of the fault injector call. It is not the time of the operation on the server.
- Short-lived connections are not covered. The app creates its clients once per run.
