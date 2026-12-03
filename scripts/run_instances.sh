#!/usr/bin/env bash
# Run several test app instances in parallel against one environment.
#
# Usage:
#   scripts/run_instances.sh <standalone|cluster|all> [<sync|async>:<workload>[:<count>] ...]
#
# Examples:
#   scripts/run_instances.sh standalone
#       Starts the STANDALONE_INSTANCES list from .env_vars.
#   scripts/run_instances.sh cluster async:basic_rw:3 sync:high_throughput
#       Starts 3 async basic_rw instances and 1 sync high_throughput instance.
#   RUN_ID=failover_1 scripts/run_instances.sh all
#       Starts both instance lists under logs/runs/failover_1/.
#
# Settings come from .env_vars (copy .env_vars_template); set ENV_VARS_FILE to
# use another file. RUN_ID names the run folder (default: the start time); pass
# the same RUN_ID to two invocations to group their output in one run folder.
#
# Every instance writes to its own folder:
#   <LOGS_ROOT>/<RUN_ID>/<topology>/<NN>_<sync|async>_<workload>/
#     app.log       app log
#     stdout.log    app stdout and stderr
#     summary.json  final test summary
#     command.txt   app command line (the password is passed in the environment)
#     exit_code     app exit code, written when the instance stops
#
# Ctrl-C (or SIGTERM to this script) stops all instances gracefully. When all
# instances have stopped, scripts/summarize_run.py prints a table of the run.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_VARS_FILE="${ENV_VARS_FILE:-$REPO_DIR/.env_vars}"

# Stop every started instance gracefully
stop_all() {
    trap - INT TERM
    [ -n "${PIDS[*]+x}" ] || return 0
    echo
    echo "Stopping all instances..."
    local pid
    for pid in "${PIDS[@]}"; do
        kill -TERM "$pid" 2>/dev/null || true
    done
}

die() {
    echo "Error: $*" >&2
    # Never leave started instances running unattended
    stop_all
    exit 1
}

usage() {
    sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

[ -f "$ENV_VARS_FILE" ] || die "$ENV_VARS_FILE not found; copy .env_vars_template to .env_vars and fill it in"
# The file is read, not exported: the app reads many env vars of its own, and
# every setting is passed to it explicitly instead.
# shellcheck source=/dev/null
source "$ENV_VARS_FILE"

TOPOLOGY="${1:-}"
[ $# -gt 0 ] && shift
case "$TOPOLOGY" in
standalone | cluster) TOPOLOGIES=("$TOPOLOGY") ;;
all) TOPOLOGIES=(standalone cluster) ;;
*) usage ;;
esac

# Relative paths in the vars file are relative to the repo
abs_path() {
    case "$1" in
    /*) echo "$1" ;;
    *) echo "$REPO_DIR/$1" ;;
    esac
}

PYTHON="${PYTHON:-python3}"
case "$PYTHON" in
*/*) PYTHON="$(abs_path "$PYTHON")" && [ -x "$PYTHON" ] || die "PYTHON=$PYTHON is not an executable" ;;
*) command -v "$PYTHON" >/dev/null || die "PYTHON=$PYTHON not found on PATH" ;;
esac
APP_PYTHONPATH="${REDIS_PY_PATH:+$(abs_path "$REDIS_PY_PATH"):}$REPO_DIR"

RUN_ID="${RUN_ID:-$(date +%Y%m%d_%H%M%S)}"
RUN_DIR="$(abs_path "${LOGS_ROOT:-logs/runs}")/$RUN_ID"

PIDS=()
NAMES=()
DIRS=()

# setting <name>: value of the variable called <name>, empty when unset
setting() {
    echo "${!1:-}"
}

upper() {
    echo "$1" | tr '[:lower:]' '[:upper:]'
}

# add_opt <flag> <value>: append "<flag> <value>" to APP_ARGS when value is set
add_opt() {
    if [ -n "$2" ]; then
        APP_ARGS+=("$1" "$2")
    fi
}

# start_instance <topology> <sync|async> <workload> <index>
start_instance() {
    local topology="$1" mode="$2" workload="$3" index="$4"
    local prefix host port password extra
    prefix="$(upper "$topology")"
    host="$(setting "${prefix}_HOST")"
    port="$(setting "${prefix}_PORT")"
    password="$(setting "${prefix}_PASSWORD")"
    extra="$(setting "${prefix}_EXTRA_ARGS")"

    local name dir
    name="$(printf '%02d' "$index")_${mode}_${workload}"
    dir="$RUN_DIR/$topology/$name"
    mkdir -p "$dir"

    local log_level="${LOG_LEVEL:-}"
    case "$workload" in
    *pubsub*) log_level="${PUBSUB_LOG_LEVEL:-$log_level}" ;;
    esac

    APP_ARGS=(
        main.py run
        --host "$host"
        --port "$port"
        --cluster-enabled "$([ "$topology" = cluster ] && echo True || echo False)"
        --async-mode "$([ "$mode" = async ] && echo True || echo False)"
        --workload-profile "$workload"
        --log-file "$dir/app.log"
        --output-file "$dir/summary.json"
        --app-name "${APP_NAME:-redis-py}-$topology-$mode"
        --instance-id "$topology-$name"
        --run-id "$RUN_ID"
    )
    add_opt --clients "${CLIENTS:-}"
    if [ "$mode" = async ]; then
        add_opt --coroutines-per-client "${COROUTINES_PER_CLIENT:-}"
    else
        add_opt --threads-per-client "${THREADS_PER_CLIENT:-}"
    fi
    add_opt --duration "${DURATION:-}"
    add_opt --max-connections "${MAX_CONNECTIONS:-}"
    add_opt --socket-timeout "${SOCKET_TIMEOUT:-}"
    add_opt --client-retry-attempts "${CLIENT_RETRY_ATTEMPTS:-}"
    add_opt --maintenance-notifications-enabled "${MAINT_NOTIFICATIONS_ENABLED:-}"
    add_opt --maintenance-relaxed-timeout "${MAINT_RELAXED_TIMEOUT:-}"
    add_opt --key-range "${KEY_RANGE:-}"
    add_opt --value-size "${VALUE_SIZE:-}"
    add_opt --log-level "$log_level"
    add_opt --otel-endpoint "${OTEL_ENDPOINT:-}"
    add_opt --otel-export-interval "${OTEL_EXPORT_INTERVAL:-}"
    # Extra args are split on spaces on purpose: they hold several arguments.
    # Globbing is off while splitting, so a "*" stays a "*".
    local word
    set -f
    for word in ${EXTRA_ARGS:-} $extra; do
        APP_ARGS+=("$word")
    done
    set +f

    printf '%q ' "$PYTHON" "${APP_ARGS[@]}" >"$dir/command.txt"
    echo >>"$dir/command.txt"

    # exec, so $! is the app's PID and signals reach the app itself
    (cd "$REPO_DIR" && REDIS_PASSWORD="$password" PYTHONPATH="$APP_PYTHONPATH" \
        PYTHONDONTWRITEBYTECODE=1 exec "$PYTHON" "${APP_ARGS[@]}") \
        >"$dir/stdout.log" 2>&1 &
    PIDS+=($!)
    NAMES+=("$topology/$name")
    DIRS+=("$dir")
    echo "  started $topology/$name (pid $!)"
}

# Plan every instance first, so a bad spec or a missing endpoint stops the
# script before any instance starts.
PLAN_TOPOLOGY=()
PLAN_MODE=()
PLAN_WORKLOAD=()
PLAN_INDEX=()
SPECS_INFO=()
for topology in "${TOPOLOGIES[@]}"; do
    prefix="$(upper "$topology")"
    if [ $# -gt 0 ]; then
        SPECS=("$@")
    else
        # Split the instance list on spaces
        read -r -a SPECS <<<"$(setting "${prefix}_INSTANCES")"
    fi
    [ -n "${SPECS[*]+x}" ] || die "no instances for $topology: pass them as arguments or set ${prefix}_INSTANCES"
    [ -n "$(setting "${prefix}_HOST")" ] && [ -n "$(setting "${prefix}_PORT")" ] ||
        die "${prefix}_HOST and ${prefix}_PORT must be set in $ENV_VARS_FILE"

    SPECS_INFO+=("$topology: ${SPECS[*]}")
    index=1
    for spec in "${SPECS[@]}"; do
        [[ "$spec" =~ ^(sync|async):([a-z_]+)(:([0-9]+))?$ ]] ||
            die "bad instance '$spec'; expected <sync|async>:<workload>[:<count>]"
        for _ in $(seq 1 "${BASH_REMATCH[4]:-1}"); do
            PLAN_TOPOLOGY+=("$topology")
            PLAN_MODE+=("${BASH_REMATCH[1]}")
            PLAN_WORKLOAD+=("${BASH_REMATCH[2]}")
            PLAN_INDEX+=("$index")
            index=$((index + 1))
        done
    done
done

mkdir -p "$RUN_DIR"

{
    echo "run_id: $RUN_ID"
    echo "started: $(date '+%Y-%m-%d %H:%M:%S %z')"
    echo "command: $0 $TOPOLOGY $*"
    echo "test_app_commit: $(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    echo "redis_py: $(PYTHONPATH="$APP_PYTHONPATH" "$PYTHON" -c 'import redis; print(redis.__version__, redis.__file__)')"
    printf '%s\n' "${SPECS_INFO[@]}"
} >"$RUN_DIR/run_info.txt"

echo "Run $RUN_ID -> $RUN_DIR"
trap stop_all INT TERM

for i in "${!PLAN_TOPOLOGY[@]}"; do
    start_instance "${PLAN_TOPOLOGY[$i]}" "${PLAN_MODE[$i]}" "${PLAN_WORKLOAD[$i]}" "${PLAN_INDEX[$i]}"
done

echo "All instances started; Ctrl-C stops them."

for i in "${!PIDS[@]}"; do
    pid="${PIDS[$i]}"
    code=0
    wait "$pid" || code=$?
    # A signal interrupts wait while the app is still shutting down: wait again
    while kill -0 "$pid" 2>/dev/null; do
        code=0
        wait "$pid" || code=$?
    done
    echo "$code" >"${DIRS[$i]}/exit_code"
    echo "  ${NAMES[$i]} exited with code $code"
done

echo "finished: $(date '+%Y-%m-%d %H:%M:%S %z')" >>"$RUN_DIR/run_info.txt"
"$PYTHON" "$REPO_DIR/scripts/summarize_run.py" "$RUN_DIR"
