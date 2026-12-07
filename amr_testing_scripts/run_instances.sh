#!/usr/bin/env bash
# Run several test app instances in parallel against one environment.
#
# Usage:
#   amr_testing_scripts/run_instances.sh <topology|all> [<sync|async>:<workload>[:<count>] ...]
#   <topology> is standalone, cluster, standalone_tls or cluster_tls.
#
# Examples:
#   amr_testing_scripts/run_instances.sh standalone
#       Starts the STANDALONE_INSTANCES list from .env_vars. Its async entries
#       start only with ASYNC_WORKLOADS=TRUE.
#   amr_testing_scripts/run_instances.sh cluster async:basic_rw:3 sync:high_throughput
#       Starts 3 async basic_rw instances and 1 sync high_throughput instance.
#   RUN_ID=failover_1 amr_testing_scripts/run_instances.sh all
#       Starts the lists of every ALL_TOPOLOGIES entry under logs/runs/<start time>_failover_1/.
#
# Settings come from amr_testing_scripts/.env_vars (copy .env_vars_template); set ENV_VARS_FILE to
# use another file.
#
# The run id names the run folder and always starts with the start time
# (YYYYMMDD_HHMMSS). RUN_ID adds a name after it: RUN_ID=failover_1 gives
# 20261207_164512_failover_1. A RUN_ID that already starts with a start time
# is kept as it is, so passing the printed run id to a second invocation groups
# the output of both in one run folder.
#
# ADDRESS_VARIANTS (for example "private_ip external_ip") starts the instance
# list once per variant, all in parallel. Each variant connects to its own
# <TOPOLOGY>_<VARIANT>_HOST and <TOPOLOGY>_<VARIANT>_PORT. Without variants,
# instances connect to <TOPOLOGY>_HOST and <TOPOLOGY>_PORT.
#
# standalone_tls and cluster_tls are separate TLS databases. Their instances
# connect with TLS and verify the server certificate with TLS_CA_CERTS. The
# hostname check is on, except when the host is an IP address.
#
# Every instance writes to its own folder (<variant>/ only with variants):
#   <LOGS_ROOT>/<RUN_ID>/<topology>/[<variant>/]<NN>_<sync|async>_<workload>/
#     app.log       app log
#     stdout.log    app stdout and stderr
#     summary.json  final test summary
#     command.txt   app command line (the password is passed in the environment)
#     exit_code     app exit code, written when the instance stops
#
# Ctrl-C (or SIGTERM to this script) stops all instances gracefully. When all
# instances have stopped, amr_testing_scripts/summarize_run.py prints a table of the run
# and writes it to summary.md and summary.csv in the run folder.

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

[ -f "$ENV_VARS_FILE" ] || die "$ENV_VARS_FILE not found; copy amr_testing_scripts/.env_vars_template to amr_testing_scripts/.env_vars and fill it in"
# The file is read, not exported: the app reads many env vars of its own, and
# every setting is passed to it explicitly instead.
# shellcheck source=/dev/null
source "$ENV_VARS_FILE"

TOPOLOGY="${1:-}"
[ $# -gt 0 ] && shift
is_topology() {
    case "$1" in
    standalone | cluster | standalone_tls | cluster_tls) return 0 ;;
    *) return 1 ;;
    esac
}
if [ "$TOPOLOGY" = all ]; then
    # Split the topology list on spaces
    read -r -a TOPOLOGIES <<<"${ALL_TOPOLOGIES:-standalone cluster}"
    [ -n "${TOPOLOGIES[*]+x}" ] || die "ALL_TOPOLOGIES is empty"
    for topology in "${TOPOLOGIES[@]}"; do
        is_topology "$topology" ||
            die "bad topology '$topology' in ALL_TOPOLOGIES; use standalone, cluster, standalone_tls or cluster_tls"
    done
elif is_topology "$TOPOLOGY"; then
    TOPOLOGIES=("$TOPOLOGY")
else
    usage
fi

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

# Prefix the start time unless RUN_ID already starts with one
if [[ ! "${RUN_ID:-}" =~ ^[0-9]{8}_[0-9]{6} ]]; then
    RUN_ID="$(date +%Y%m%d_%H%M%S)${RUN_ID:+_$RUN_ID}"
fi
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

# TRUE also starts the async entries of the instance lists
case "$(upper "${ASYNC_WORKLOADS:-FALSE}")" in
TRUE) ASYNC_WORKLOADS=TRUE ;;
FALSE) ASYNC_WORKLOADS=FALSE ;;
*) die "ASYNC_WORKLOADS must be TRUE or FALSE, not '$ASYNC_WORKLOADS'" ;;
esac

# add_opt <flag> <value>: append "<flag> <value>" to APP_ARGS when value is set
add_opt() {
    if [ -n "$2" ]; then
        APP_ARGS+=("$1" "$2")
    fi
}

# address_prefix <topology> <variant>: prefix of the HOST and PORT settings,
# <TOPOLOGY>_<VARIANT>, or <TOPOLOGY> when the variant is empty
address_prefix() {
    echo "$(upper "$1")${2:+_$(upper "$2")}"
}

# start_instance <topology> <variant> <sync|async> <workload> <index>
# <variant> is empty when ADDRESS_VARIANTS is not set
start_instance() {
    local topology="$1" variant="$2" mode="$3" workload="$4" index="$5"
    local prefix address host port password extra endpoint_type
    prefix="$(upper "$topology")"
    address="$(address_prefix "$topology" "$variant")"
    host="$(setting "${address}_HOST")"
    port="$(setting "${address}_PORT")"
    password="$(setting "${prefix}_PASSWORD")"
    extra="$(setting "${prefix}_EXTRA_ARGS")"
    endpoint_type="$(setting "${prefix}_MAINT_ENDPOINT_TYPE")"

    local group name dir
    group="$topology${variant:+/$variant}"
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
        --cluster-enabled "$([[ "$topology" == cluster* ]] && echo True || echo False)"
        --async-mode "$([ "$mode" = async ] && echo True || echo False)"
        --workload-profile "$workload"
        --log-file "$dir/app.log"
        --output-file "$dir/summary.json"
        --app-name "${APP_NAME:-redis-py}-$topology${variant:+-$variant}-$mode"
        --instance-id "$topology-${variant:+$variant-}$name"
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
    add_opt --maintenance-endpoint-type "$endpoint_type"
    add_opt --key-range "${KEY_RANGE:-}"
    add_opt --value-size "${VALUE_SIZE:-}"
    add_opt --log-level "$log_level"
    add_opt --otel-endpoint "${OTEL_ENDPOINT:-}"
    add_opt --otel-export-interval "${OTEL_EXPORT_INTERVAL:-}"
    if [[ "$topology" == *_tls ]]; then
        APP_ARGS+=(--ssl-enabled True --ssl-ca-certs "$TLS_CA_FILE")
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
    NAMES+=("$group/$name")
    DIRS+=("$dir")
    echo "  started $group/$name (pid $!)"
}

# Plan every instance first, so a bad spec or a missing endpoint stops the
# script before any instance starts.
PLAN_TOPOLOGY=()
PLAN_VARIANT=()
PLAN_MODE=()
PLAN_WORKLOAD=()
PLAN_INDEX=()
SPECS_INFO=()
# Split the variant list on spaces; one empty variant when it is not set
read -r -a VARIANTS <<<"${ADDRESS_VARIANTS:-}"
[ -n "${VARIANTS[*]+x}" ] || VARIANTS=("")
for variant in "${VARIANTS[@]}"; do
    [ -z "$variant" ] || [[ "$variant" =~ ^[a-z0-9_]+$ ]] ||
        die "bad address variant '$variant'; use lowercase letters, digits and _"
done
TLS_CA_FILE=""
for topology in "${TOPOLOGIES[@]}"; do
    if [[ "$topology" == *_tls ]] && [ -z "$TLS_CA_FILE" ]; then
        [ -n "${TLS_CA_CERTS:-}" ] || die "TLS_CA_CERTS must be set in $ENV_VARS_FILE for $topology"
        TLS_CA_FILE="$(abs_path "$TLS_CA_CERTS")"
        [ -f "$TLS_CA_FILE" ] || die "TLS_CA_CERTS file $TLS_CA_FILE not found"
    fi
done
for topology in "${TOPOLOGIES[@]}"; do
    prefix="$(upper "$topology")"
    if [ $# -gt 0 ]; then
        SPECS=("$@")
    else
        list="$(setting "${prefix}_INSTANCES")"
        # An empty TLS list falls back to the list of the same topology without TLS
        if [ -z "$list" ] && [[ "$topology" == *_tls ]]; then
            list="$(setting "$(upper "${topology%_tls}")_INSTANCES")"
        fi
        # Split the instance list on spaces
        read -r -a LISTED <<<"$list"
        SPECS=()
        for spec in ${LISTED[@]+"${LISTED[@]}"}; do
            [ "$ASYNC_WORKLOADS" = TRUE ] || [[ "$spec" != async:* ]] || continue
            SPECS+=("$spec")
        done
        [ -n "${SPECS[*]+x}" ] || [ -z "${LISTED[*]+x}" ] ||
            die "${prefix}_INSTANCES has only async instances; set ASYNC_WORKLOADS=TRUE to start them"
    fi
    [ -n "${SPECS[*]+x}" ] || die "no instances for $topology: pass them as arguments or set ${prefix}_INSTANCES"
    for spec in "${SPECS[@]}"; do
        [[ "$spec" =~ ^(sync|async):([a-z_]+)(:([0-9]+))?$ ]] ||
            die "bad instance '$spec'; expected <sync|async>:<workload>[:<count>]"
    done
    SPECS_INFO+=("$topology: ${SPECS[*]}")

    for variant in "${VARIANTS[@]}"; do
        address="$(address_prefix "$topology" "$variant")"
        [ -n "$(setting "${address}_HOST")" ] && [ -n "$(setting "${address}_PORT")" ] ||
            die "${address}_HOST and ${address}_PORT must be set in $ENV_VARS_FILE"
        index=1
        for spec in "${SPECS[@]}"; do
            [[ "$spec" =~ ^(sync|async):([a-z_]+)(:([0-9]+))?$ ]]
            for _ in $(seq 1 "${BASH_REMATCH[4]:-1}"); do
                PLAN_TOPOLOGY+=("$topology")
                PLAN_VARIANT+=("$variant")
                PLAN_MODE+=("${BASH_REMATCH[1]}")
                PLAN_WORKLOAD+=("${BASH_REMATCH[2]}")
                PLAN_INDEX+=("$index")
                index=$((index + 1))
            done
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
    echo "address_variants: ${ADDRESS_VARIANTS:-none}"
    echo "tls_ca_certs: ${TLS_CA_FILE:-none}"
    echo "async_workloads: $ASYNC_WORKLOADS"
    printf '%s\n' "${SPECS_INFO[@]}"
} >"$RUN_DIR/run_info.txt"

echo "Run $RUN_ID -> $RUN_DIR"
trap stop_all INT TERM

for i in "${!PLAN_TOPOLOGY[@]}"; do
    start_instance "${PLAN_TOPOLOGY[$i]}" "${PLAN_VARIANT[$i]}" "${PLAN_MODE[$i]}" \
        "${PLAN_WORKLOAD[$i]}" "${PLAN_INDEX[$i]}"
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
