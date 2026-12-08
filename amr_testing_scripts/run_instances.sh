#!/usr/bin/env bash
# Run several test app instances in parallel against one database.
#
# Usage:
#   amr_testing_scripts/run_instances.sh <test type> <seconds> [<sync|async>:<workload>[:<count>] ...]
#   <test type> is standalone, standalone_tls, cluster or cluster_tls.
#   <seconds> is the test duration.
#
# Examples:
#   amr_testing_scripts/run_instances.sh standalone 300
#       Runs the INSTANCES list from .env_vars against the standalone database
#       for 300 seconds.
#   RUN_ID=failover_1 amr_testing_scripts/run_instances.sh cluster_tls 600
#       Names the run folder logs/runs/<start time>_failover_1/.
#   amr_testing_scripts/run_instances.sh cluster 60 async:basic_rw sync:high_throughput
#       Runs these instances instead of the INSTANCES list.
#
# Settings come from amr_testing_scripts/.env_vars (copy .env_vars_template).
# amr_testing_scripts/new_machine_setup.md describes them per test type.
#
# The run id names the run folder and starts with the start time
# (YYYYMMDD_HHMMSS). RUN_ID adds a name after it: RUN_ID=failover_1 gives
# 20261208_164512_failover_1.
#
# The instances run once per address variant in ADDRESS_VARIANTS, all in
# parallel. Each variant connects to its own <TEST TYPE>_<VARIANT>_HOST and
# _PORT; a variant without them is skipped.
#
# The TLS test types connect with TLS and verify the server certificate with
# TLS_CA_CERTS, or with the system CA store when it is empty. The hostname
# check is on, except when the host is an IP address.
#
# Every instance writes to its own folder:
#   <LOGS_ROOT>/<run id>/<test type>/<variant>/<NN>_<sync|async>_<workload>/
#     app.log       app log
#     stdout.log    app stdout and stderr
#     summary.json  final test summary
#     command.txt   app command line (the password is passed in the environment)
#     exit_code     app exit code, written when the instance stops
#
# Ctrl-C (or SIGTERM to this script) stops all instances gracefully. When all
# instances have stopped, amr_testing_scripts/summarize_run.py prints a table of
# the run and writes it to summary.md and summary.csv in the run folder.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_VARS_FILE="${ENV_VARS_FILE:-$REPO_DIR/amr_testing_scripts/.env_vars}"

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
    sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

TOPOLOGY="${1:-}"
DURATION="${2:-}"
case "$TOPOLOGY" in
standalone | standalone_tls | cluster | cluster_tls) ;;
*) usage ;;
esac
[[ "$DURATION" =~ ^[1-9][0-9]*$ ]] || usage
shift 2

[ -f "$ENV_VARS_FILE" ] || die "$ENV_VARS_FILE not found; copy amr_testing_scripts/.env_vars_template to amr_testing_scripts/.env_vars and fill it in"
# The file is read, not exported: the app reads many env vars of its own, and
# every setting is passed to it explicitly instead.
# shellcheck source=/dev/null
source "$ENV_VARS_FILE"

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

RUN_ID="$(date +%Y%m%d_%H%M%S)${RUN_ID:+_$RUN_ID}"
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

PREFIX="$(upper "$TOPOLOGY")"
PASSWORD="$(setting "${PREFIX}_PASSWORD")"
ENDPOINT_TYPE="$(setting "${PREFIX}_MAINT_ENDPOINT_TYPE")"

TLS_CA_FILE=""
if [[ "$TOPOLOGY" == *_tls ]] && [ -n "${TLS_CA_CERTS:-}" ]; then
    TLS_CA_FILE="$(abs_path "$TLS_CA_CERTS")"
    [ -f "$TLS_CA_FILE" ] || die "TLS_CA_CERTS file $TLS_CA_FILE not found"
fi

# add_opt <flag> <value>: append "<flag> <value>" to APP_ARGS when value is set
add_opt() {
    if [ -n "$2" ]; then
        APP_ARGS+=("$1" "$2")
    fi
}

# address_prefix <variant>: prefix of the HOST and PORT settings,
# <TEST TYPE>_<VARIANT>, or <TEST TYPE> when the variant is empty
address_prefix() {
    echo "$PREFIX${1:+_$(upper "$1")}"
}

# start_instance <variant> <sync|async> <workload> <index>
# <variant> is empty when ADDRESS_VARIANTS is not set
start_instance() {
    local variant="$1" mode="$2" workload="$3" index="$4"
    local address host port
    address="$(address_prefix "$variant")"
    host="$(setting "${address}_HOST")"
    port="$(setting "${address}_PORT")"

    local group name dir
    group="$TOPOLOGY${variant:+/$variant}"
    name="$(printf '%02d' "$index")_${mode}_${workload}"
    dir="$RUN_DIR/$group/$name"
    mkdir -p "$dir"

    local log_level="${LOG_LEVEL:-}"
    case "$workload" in
    *pubsub*) log_level="${PUBSUB_LOG_LEVEL:-$log_level}" ;;
    esac

    APP_ARGS=(
        main.py run
        --host "$host"
        --port "$port"
        --cluster-enabled "$([[ "$TOPOLOGY" == cluster* ]] && echo True || echo False)"
        --async-mode "$([ "$mode" = async ] && echo True || echo False)"
        --workload-profile "$workload"
        --duration "$DURATION"
        --log-file "$dir/app.log"
        --output-file "$dir/summary.json"
        --app-name "${APP_NAME:-redis-py}-$TOPOLOGY${variant:+-$variant}-$mode"
        --instance-id "$TOPOLOGY-${variant:+$variant-}$name"
        --run-id "$RUN_ID"
    )
    add_opt --clients "${CLIENTS:-}"
    if [ "$mode" = async ]; then
        add_opt --coroutines-per-client "${COROUTINES_PER_CLIENT:-}"
    else
        add_opt --threads-per-client "${THREADS_PER_CLIENT:-}"
    fi
    add_opt --max-connections "${MAX_CONNECTIONS:-}"
    add_opt --socket-timeout "${SOCKET_TIMEOUT:-}"
    add_opt --client-retry-attempts "${CLIENT_RETRY_ATTEMPTS:-}"
    add_opt --maintenance-notifications-enabled "${MAINT_NOTIFICATIONS_ENABLED:-}"
    add_opt --maintenance-relaxed-timeout "${MAINT_RELAXED_TIMEOUT:-}"
    add_opt --maintenance-endpoint-type "$ENDPOINT_TYPE"
    add_opt --key-range "${KEY_RANGE:-}"
    add_opt --value-size "${VALUE_SIZE:-}"
    add_opt --log-level "$log_level"
    add_opt --otel-endpoint "${OTEL_ENDPOINT:-}"
    add_opt --otel-export-interval "${OTEL_EXPORT_INTERVAL:-}"
    if [[ "$TOPOLOGY" == *_tls ]]; then
        APP_ARGS+=(--ssl-enabled True)
        add_opt --ssl-ca-certs "$TLS_CA_FILE"
        # An IP address never matches the certificate name
        if [[ "$host" =~ ^[0-9]+(\.[0-9]+){3}$ || "$host" == *:* ]]; then
            APP_ARGS+=(--ssl-check-hostname False)
        else
            APP_ARGS+=(--ssl-check-hostname True)
        fi
    fi
    # Extra args are split on spaces on purpose: they hold several arguments.
    # Globbing is off while splitting, so a "*" stays a "*".
    local word
    set -f
    for word in ${EXTRA_ARGS:-}; do
        APP_ARGS+=("$word")
    done
    set +f

    printf '%q ' "$PYTHON" "${APP_ARGS[@]}" >"$dir/command.txt"
    echo >>"$dir/command.txt"

    # exec, so $! is the app's PID and signals reach the app itself
    (cd "$REPO_DIR" && REDIS_PASSWORD="$PASSWORD" PYTHONPATH="$APP_PYTHONPATH" \
        PYTHONDONTWRITEBYTECODE=1 exec "$PYTHON" "${APP_ARGS[@]}") \
        >"$dir/stdout.log" 2>&1 &
    PIDS+=($!)
    NAMES+=("$group/$name")
    DIRS+=("$dir")
    echo "  started $group/$name (pid $!)"
}

# Plan every instance first, so a bad spec stops the script before any
# instance starts. A variant without an address is skipped.
if [ $# -gt 0 ]; then
    SPECS=("$@")
else
    # Split the instance list on spaces
    read -r -a SPECS <<<"${INSTANCES:-}"
fi
[ -n "${SPECS[*]+x}" ] || die "no instances: pass them as arguments or set INSTANCES in $ENV_VARS_FILE"
for spec in "${SPECS[@]}"; do
    [[ "$spec" =~ ^(sync|async):([a-z_]+)(:([0-9]+))?$ ]] ||
        die "bad instance '$spec'; expected <sync|async>:<workload>[:<count>]"
done

# Split the variant list on spaces; one empty variant when it is not set
read -r -a VARIANTS <<<"${ADDRESS_VARIANTS:-}"
[ -n "${VARIANTS[*]+x}" ] || VARIANTS=("")
SKIPPED=()
PLAN_VARIANT=()
PLAN_MODE=()
PLAN_WORKLOAD=()
PLAN_INDEX=()
for variant in "${VARIANTS[@]}"; do
    [ -z "$variant" ] || [[ "$variant" =~ ^[a-z0-9_]+$ ]] ||
        die "bad address variant '$variant'; use lowercase letters, digits and _"
    address="$(address_prefix "$variant")"
    if [ -z "$(setting "${address}_HOST")" ] || [ -z "$(setting "${address}_PORT")" ]; then
        SKIPPED+=("${variant:-$TOPOLOGY}")
        echo "Skipping $TOPOLOGY${variant:+/$variant}: ${address}_HOST or ${address}_PORT is not set" >&2
        continue
    fi
    index=1
    for spec in "${SPECS[@]}"; do
        [[ "$spec" =~ ^(sync|async):([a-z_]+)(:([0-9]+))?$ ]]
        for _ in $(seq 1 "${BASH_REMATCH[4]:-1}"); do
            PLAN_VARIANT+=("$variant")
            PLAN_MODE+=("${BASH_REMATCH[1]}")
            PLAN_WORKLOAD+=("${BASH_REMATCH[2]}")
            PLAN_INDEX+=("$index")
            index=$((index + 1))
        done
    done
done
[ -n "${PLAN_MODE[*]+x}" ] ||
    die "nothing to run: no ${PREFIX}_<VARIANT>_HOST and _PORT is set in $ENV_VARS_FILE"
SKIPPED_INFO="${SKIPPED[*]+${SKIPPED[*]}}"

if [[ "$TOPOLOGY" == *_tls ]]; then
    TLS_INFO="${TLS_CA_FILE:-system CA store}"
else
    TLS_INFO="no TLS"
fi

mkdir -p "$RUN_DIR"

{
    echo "run_id: $RUN_ID"
    echo "started: $(date '+%Y-%m-%d %H:%M:%S %z')"
    echo "command: $0 $TOPOLOGY $DURATION $*"
    echo "test_type: $TOPOLOGY"
    echo "duration_seconds: $DURATION"
    echo "test_app_commit: $(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    echo "redis_py: $(PYTHONPATH="$APP_PYTHONPATH" "$PYTHON" -c 'import redis; print(redis.__version__, redis.__file__)')"
    echo "address_variants: ${ADDRESS_VARIANTS:-none}"
    echo "skipped (no address): ${SKIPPED_INFO:-none}"
    echo "tls_ca_certs: $TLS_INFO"
    echo "instances: ${SPECS[*]}"
} >"$RUN_DIR/run_info.txt"

echo "Run $RUN_ID -> $RUN_DIR"
trap stop_all INT TERM

for i in "${!PLAN_MODE[@]}"; do
    start_instance "${PLAN_VARIANT[$i]}" "${PLAN_MODE[$i]}" "${PLAN_WORKLOAD[$i]}" "${PLAN_INDEX[$i]}"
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
"$PYTHON" "$REPO_DIR/amr_testing_scripts/summarize_run.py" "$RUN_DIR"
