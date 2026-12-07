#!/usr/bin/env bash
# Start a run of amr_testing_scripts/run_instances.sh on a machine set up by
# remote_setup.sh.
#
# Usage:
#   amr_testing_scripts/remote_run.sh [<run_instances.sh arguments>]
#
# Examples:
#   amr_testing_scripts/remote_run.sh
#       Runs "all" (every topology in ALL_TOPOLOGIES) in the foreground.
#   DETACH=1 RUN_ID=failover_1 amr_testing_scripts/remote_run.sh
#       Runs in the background with nohup, so the run survives an SSH logout.
#   DETACH=1 RUN_ID=tls_only amr_testing_scripts/remote_run.sh cluster_tls
#       Runs one topology with the instance list from the settings file.
#   ENV_VARS_FILE=amr_testing_scripts/.env_vars_long DETACH=1 amr_testing_scripts/remote_run.sh
#       Runs with another settings file.
#
# Settings come from amr_testing_scripts/.env_vars, written by remote_setup.sh.
# Each run reads the file when it starts: edit it between runs to change the
# next run, without affecting runs that are already going. For several setups
# side by side, copy it (for example to .env_vars_long), edit the copy and pass
# it as ENV_VARS_FILE. Relative paths are relative to the repo.
#
# Every run gets its own run id, run folder and log, so runs can follow each
# other or run at the same time.
#
# Environment:
#   RUN_ID         adds a name to the run id. The run id always starts with the
#                  start time: RUN_ID=failover_1 gives 20261207_164512_failover_1.
#   DETACH         set to 1 to run in the background. Output goes to
#                  logs/remote_run_<run id>.log; stop the run with the printed
#                  "kill -TERM <pid>", which stops all instances gracefully.
#   ENV_VARS_FILE  settings file (default: amr_testing_scripts/.env_vars).

set -euo pipefail

die() {
    echo "Error: $*" >&2
    exit 1
}

case "${1:-}" in
-h | --help)
    sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
    ;;
esac

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

ENV_VARS_FILE="${ENV_VARS_FILE:-amr_testing_scripts/.env_vars}"
case "$ENV_VARS_FILE" in
/*) ;;
*) ENV_VARS_FILE="$REPO_DIR/$ENV_VARS_FILE" ;;
esac
export ENV_VARS_FILE
[ -f "$ENV_VARS_FILE" ] ||
    die "$ENV_VARS_FILE not found; run remote_setup.sh first, or set ENV_VARS_FILE"

ARGS=("$@")
[ $# -gt 0 ] || ARGS=(all)

# Same run id as run_instances.sh builds, so the log and the run folder match:
# the start time, then RUN_ID as a name, unless RUN_ID already starts with a time
if [[ ! "${RUN_ID:-}" =~ ^[0-9]{8}_[0-9]{6} ]]; then
    RUN_ID="$(date +%Y%m%d_%H%M%S)${RUN_ID:+_$RUN_ID}"
fi
export RUN_ID

if [ "${DETACH:-0}" = 1 ]; then
    mkdir -p logs
    log="$REPO_DIR/logs/remote_run_$RUN_ID.log"
    nohup amr_testing_scripts/run_instances.sh "${ARGS[@]}" </dev/null >"$log" 2>&1 &
    echo "Started run $RUN_ID in the background (pid $!)"
    echo "  settings: $ENV_VARS_FILE"
    echo "  output:   $log"
    echo "  stop:     kill -TERM $!"
else
    exec amr_testing_scripts/run_instances.sh "${ARGS[@]}"
fi
