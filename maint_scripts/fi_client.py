"""Minimal client for the Redis Enterprise fault injector, plus endpoint lookup.

Environment:
    FAULT_INJECTOR_URL     fault injector base URL (default http://localhost:20324)
    ENDPOINTS_CONFIG_PATH  endpoints.json written by the env deployment
                           (default endpoints.json in the repo root, ignored by git)

Only the standard library is used, so the scripts run with any Python 3.
"""

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

FI_URL = os.environ.get("FAULT_INJECTOR_URL", "http://localhost:20324").rstrip("/")
ENDPOINTS_PATH = Path(
    os.environ.get(
        "ENDPOINTS_CONFIG_PATH",
        Path(__file__).resolve().parents[1] / "endpoints.json",
    )
)

# Short names for the databases the deployment creates
DB_NAMES = {"standalone": "m-standard", "cluster": "pubsub-oss-api"}

COMPLETED_STATUSES = ("finished", "success", "failed")


class FaultInjectorError(Exception):
    pass


def load_endpoint(db: str) -> dict:
    """Return the endpoints.json entry for a short name or a database name."""
    endpoints = json.loads(ENDPOINTS_PATH.read_text())
    name = DB_NAMES.get(db, db)
    if name not in endpoints:
        raise FaultInjectorError(
            f"database {name!r} not in {ENDPOINTS_PATH}; have {sorted(endpoints)}"
        )
    return endpoints[name]


def host_port(endpoint: dict) -> tuple[str, int]:
    """Host and port of the database's first endpoint URL."""
    url = endpoint["endpoints"][0].split("//", 1)[1]
    host, port = url.rsplit(":", 1)
    return host, int(port)


def _request(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    request = urllib.request.Request(
        f"{FI_URL}{path}", method=method, data=data, headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as e:
        raise FaultInjectorError(
            f"{method} {path} -> HTTP {e.code}: {e.read().decode()[:500]}"
        ) from e


def run_action(action_type: str, parameters: dict, timeout: float = 900) -> dict:
    """Submit an action, wait until it completes, and return its final status.

    Raises FaultInjectorError when the action fails or does not finish in time.
    """
    submitted = _request(
        "POST", "/action", {"type": action_type, "parameters": parameters}
    )
    action_id = submitted.get("action_id")
    if not action_id:
        raise FaultInjectorError(f"no action_id in response: {submitted}")

    start = time.monotonic()
    print(f"[fi] {action_type} {parameters} -> action {action_id}", flush=True)
    while time.monotonic() - start < timeout:
        status = _request("GET", f"/action/{action_id}")
        state = status.get("status", "unknown")
        if state in COMPLETED_STATUSES:
            elapsed = time.monotonic() - start
            print(f"[fi] {action_type} {state} after {elapsed:.1f}s", flush=True)
            if state == "failed":
                raise FaultInjectorError(f"{action_type} failed: {status}")
            return status
        time.sleep(1)
    raise FaultInjectorError(f"{action_type} did not finish within {timeout}s")


def trigger(event: str, bdb_id: int, hold: float = 0) -> list[dict]:
    """Run one maintenance event against a database and return the action results.

    Events:
        migrate           move all master shards to a node holding none of the db
        failover          fail over the db's master shard to its replica
        node_maintenance  put a node with master shards into maintenance, wait
                          `hold` seconds, then take it out and move the shards back
    """
    params = {"bdb_id": bdb_id, "cluster_index": 0}
    if event == "migrate":
        return [run_action("migrate", params)]
    if event == "failover":
        return [run_action("failover", params)]
    if event == "node_maintenance":
        entered = run_action(
            "node_maintenance", {**params, "mode": "enter", "wait_for_active": True}
        )
        node_id = (entered.get("output") or {}).get("node_id")
        if node_id is None:
            raise FaultInjectorError(f"enter reported no node_id: {entered}")
        print(f"[fi] node {node_id} in maintenance, holding {hold:.0f}s", flush=True)
        try:
            time.sleep(hold)
        finally:
            # Always take the node out again: a node left in maintenance keeps
            # max_listeners=0 and breaks later runs on the shared cluster.
            exited = run_action(
                "node_maintenance",
                {**params, "mode": "exit", "node_id": node_id, "wait_for_active": True},
            )
        return [entered, exited]
    raise FaultInjectorError(f"unknown event {event!r}")


EVENTS = ("migrate", "failover", "node_maintenance")
