#!/usr/bin/env python3
"""Trigger one maintenance event on a database of the deployed RE cluster.

Examples:
    python3 maint_scripts/trigger_event.py migrate --db standalone
    python3 maint_scripts/trigger_event.py failover --db cluster
    python3 maint_scripts/trigger_event.py node_maintenance --db cluster --hold 30

Run it while the test app is running against the same database to watch how the
client handles the event. See fi_client.py for the environment variables.
"""

import argparse
import json

from fi_client import DB_NAMES, EVENTS, load_endpoint, trigger


def main():
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").strip().splitlines()[0]
    )
    parser.add_argument("event", choices=EVENTS)
    parser.add_argument(
        "--db",
        default="standalone",
        help=f"short name ({', '.join(DB_NAMES)}) or endpoints.json database name",
    )
    parser.add_argument(
        "--hold",
        type=float,
        default=20,
        help="node_maintenance only: seconds the node stays in maintenance",
    )
    args = parser.parse_args()

    endpoint = load_endpoint(args.db)
    results = trigger(args.event, endpoint["bdb_id"], hold=args.hold)
    for result in results:
        print(json.dumps(result.get("output"), indent=2, default=str)[:2000])


if __name__ == "__main__":
    main()
