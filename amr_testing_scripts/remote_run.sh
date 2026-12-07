#!/usr/bin/env bash
# Set up the test app on a machine and run amr_testing_scripts/run_instances.sh there.
#
# Usage:
#   ./remote_run.sh [<run_instances.sh arguments>]
#
# Examples:
#   ./remote_run.sh
#       Runs run_instances.sh with RUN_ARGS from the settings below.
#   ./remote_run.sh cluster async:basic_rw:3 sync:high_throughput
#       Runs run_instances.sh with these arguments instead.
#   DETACH=1 RUN_ID=failover_1 ./remote_run.sh all
#       Runs in the background with nohup, so the run survives an SSH logout.
#
# The script needs only itself: copy it to the machine, edit the settings
# below, and run it. Each run:
#   1. installs git and make with apt or dnf when they are missing,
#   2. clones the repo into WORK_DIR, or updates an existing clone,
#   3. runs "make install-python311", which installs Python 3.11 when it is
#      missing, and "make install-deps-venv", which creates WORK_DIR/venv and
#      installs requirements.txt into it,
#   4. writes WORK_DIR/amr_testing_scripts/.env_vars from .env_vars_template
#      and ENV_VARS_OVERRIDES,
#   5. starts amr_testing_scripts/run_instances.sh.
# Installing system packages needs root or sudo. All Python packages go into
# the venv; the system Python is left unchanged.
#
# Environment:
#   RUN_ID  adds a name to the run id. The run id always starts with the start
#           time: RUN_ID=failover_1 gives 20261207_164512_failover_1. It names
#           the run folder.
#   DETACH  set to 1 to run in the background. Output goes to
#           WORK_DIR/logs/remote_run_<run id>.log; stop the run with the
#           printed "kill -TERM <pid>", which stops all instances gracefully.

set -euo pipefail

# ===========================================================================
# Settings: edit these before running the script
# ===========================================================================

REPO_URL="https://github.com/redis-developer/redis-py-test-app.git"
# Branch or tag of the test app
REPO_REF="main"
# Where the repo is cloned
WORK_DIR="$HOME/redis-py-test-app"

# Set to 0 to never install system packages; the script then stops when git,
# make or python3.11 is missing
INSTALL_PACKAGES="1"

# run_instances.sh arguments used when none are given on the command line.
# "all" starts both instance lists from .env_vars (STANDALONE_INSTANCES and
# CLUSTER_INSTANCES), once per address variant, all in parallel.
RUN_ARGS="all"

# Lines added to .env_vars after the template, in the same format as
# .env_vars_template. They override the template values, and any setting from
# the template can be added here. Keep the quotes around EOF: they keep
# characters such as $ or ` in passwords as they are.
#
# Every address variant needs its HOST and PORT for every database in
# ALL_TOPOLOGIES (template default: standalone, cluster, standalone_tls and
# cluster_tls). Without TLS databases, set ALL_TOPOLOGIES="standalone cluster".
# Maintenance endpoint types (template defaults): "none" for standalone,
# detected by redis-py for cluster.
ENV_VARS_OVERRIDES=$(
    cat <<'EOF'
STANDALONE_PASSWORD=''
CLUSTER_PASSWORD=''
STANDALONE_TLS_PASSWORD=''
CLUSTER_TLS_PASSWORD=''

ADDRESS_VARIANTS="private_ip external_ip private_hostname external_hostname"

STANDALONE_PRIVATE_IP_HOST=""
STANDALONE_PRIVATE_IP_PORT=""
STANDALONE_EXTERNAL_IP_HOST=""
STANDALONE_EXTERNAL_IP_PORT=""
STANDALONE_PRIVATE_HOSTNAME_HOST=""
STANDALONE_PRIVATE_HOSTNAME_PORT=""
STANDALONE_EXTERNAL_HOSTNAME_HOST=""
STANDALONE_EXTERNAL_HOSTNAME_PORT=""

CLUSTER_PRIVATE_IP_HOST=""
CLUSTER_PRIVATE_IP_PORT=""
CLUSTER_EXTERNAL_IP_HOST=""
CLUSTER_EXTERNAL_IP_PORT=""
CLUSTER_PRIVATE_HOSTNAME_HOST=""
CLUSTER_PRIVATE_HOSTNAME_PORT=""
CLUSTER_EXTERNAL_HOSTNAME_HOST=""
CLUSTER_EXTERNAL_HOSTNAME_PORT=""

STANDALONE_TLS_PRIVATE_IP_HOST=""
STANDALONE_TLS_PRIVATE_IP_PORT=""
STANDALONE_TLS_EXTERNAL_IP_HOST=""
STANDALONE_TLS_EXTERNAL_IP_PORT=""
STANDALONE_TLS_PRIVATE_HOSTNAME_HOST=""
STANDALONE_TLS_PRIVATE_HOSTNAME_PORT=""
STANDALONE_TLS_EXTERNAL_HOSTNAME_HOST=""
STANDALONE_TLS_EXTERNAL_HOSTNAME_PORT=""

CLUSTER_TLS_PRIVATE_IP_HOST=""
CLUSTER_TLS_PRIVATE_IP_PORT=""
CLUSTER_TLS_EXTERNAL_IP_HOST=""
CLUSTER_TLS_EXTERNAL_IP_PORT=""
CLUSTER_TLS_PRIVATE_HOSTNAME_HOST=""
CLUSTER_TLS_PRIVATE_HOSTNAME_PORT=""
CLUSTER_TLS_EXTERNAL_HOSTNAME_HOST=""
CLUSTER_TLS_EXTERNAL_HOSTNAME_PORT=""

DURATION="300"
EOF
)

# CA certificate (PEM) for the TLS databases, for example the cluster's proxy
# certificate (proxy_cert from GET https://<cluster>:9443/v1/cluster/certificates).
# It is written to amr_testing_scripts/tls_ca.pem and used as TLS_CA_CERTS.
# Paste it between the EOF lines; leave it empty when there are no TLS databases.
TLS_CA_CERT_PEM=$(
    cat <<'EOF'
EOF
)

# ===========================================================================

die() {
    echo "Error: $*" >&2
    exit 1
}

usage() {
    sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

case "${1:-}" in
-h | --help) usage ;;
esac

# as_root <command...>: run a command as root, with sudo when needed
as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    elif command -v sudo >/dev/null; then
        sudo "$@"
    else
        die "installing system packages needs root or sudo: $*"
    fi
}

# 1. git and make: they are needed to clone the repo and run its Makefile,
# which installs Python
missing=()
command -v git >/dev/null || missing+=(git)
command -v make >/dev/null || missing+=(make)
if [ -n "${missing[*]+x}" ]; then
    [ "$INSTALL_PACKAGES" = 1 ] ||
        die "${missing[*]} not found, and INSTALL_PACKAGES is not 1"
    echo "Installing ${missing[*]}..."
    if command -v apt-get >/dev/null; then
        as_root apt-get update
        as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y \
            --no-install-recommends ca-certificates "${missing[@]}"
    elif command -v dnf >/dev/null; then
        as_root dnf install -y "${missing[@]}"
    else
        die "no supported package manager (apt, dnf); install ${missing[*]} first"
    fi
fi

# 2. Clone or update the repo
if [ -d "$WORK_DIR/.git" ]; then
    echo "Updating $WORK_DIR to $REPO_REF..."
    cd "$WORK_DIR"
    git diff --quiet && git diff --cached --quiet ||
        die "$WORK_DIR has local changes; commit or discard them first"
    git fetch --tags origin
    git checkout "$REPO_REF"
    # Tags and commits leave HEAD detached: there is nothing to pull
    if git symbolic-ref -q HEAD >/dev/null; then
        git pull --ff-only
    fi
else
    echo "Cloning $REPO_URL ($REPO_REF) into $WORK_DIR..."
    git clone --branch "$REPO_REF" "$REPO_URL" "$WORK_DIR"
    cd "$WORK_DIR"
fi
echo "Test app at $(git rev-parse --short HEAD)"

# 3. Python 3.11 and the venv, from the Makefile
if [ "$INSTALL_PACKAGES" = 1 ]; then
    make install-python311
else
    command -v python3.11 >/dev/null ||
        die "python3.11 not found, and INSTALL_PACKAGES is not 1"
fi
# Installs requirements.txt, which pins the redis-py version
make install-deps-venv

# 4. Settings file for run_instances.sh. It holds passwords, so only the
# owner can read it.
rm -f amr_testing_scripts/.env_vars amr_testing_scripts/tls_ca.pem
if [ -n "$TLS_CA_CERT_PEM" ]; then
    echo "$TLS_CA_CERT_PEM" >amr_testing_scripts/tls_ca.pem
fi
(
    umask 077
    {
        cat amr_testing_scripts/.env_vars_template
        echo
        echo "# Overrides from amr_testing_scripts/remote_run.sh"
        # The Makefile creates the venv in venv/
        echo 'PYTHON="venv/bin/python3"'
        if [ -n "$TLS_CA_CERT_PEM" ]; then
            echo 'TLS_CA_CERTS="amr_testing_scripts/tls_ca.pem"'
        fi
        echo "$ENV_VARS_OVERRIDES"
    } >amr_testing_scripts/.env_vars
)
export ENV_VARS_FILE="$WORK_DIR/amr_testing_scripts/.env_vars"

# 5. Run
if [ $# -gt 0 ]; then
    ARGS=("$@")
else
    # Split the arguments on spaces
    read -r -a ARGS <<<"$RUN_ARGS"
fi
# Same run id as run_instances.sh builds, so the log and the run folder match:
# the start time, then RUN_ID as a name, unless RUN_ID already starts with a time
if [[ ! "${RUN_ID:-}" =~ ^[0-9]{8}_[0-9]{6} ]]; then
    RUN_ID="$(date +%Y%m%d_%H%M%S)${RUN_ID:+_$RUN_ID}"
fi
export RUN_ID

if [ "${DETACH:-0}" = 1 ]; then
    mkdir -p logs
    log="$WORK_DIR/logs/remote_run_$RUN_ID.log"
    nohup amr_testing_scripts/run_instances.sh ${ARGS[@]+"${ARGS[@]}"} </dev/null >"$log" 2>&1 &
    echo "Started run $RUN_ID in the background (pid $!)"
    echo "  output:  $log"
    echo "  stop:    kill -TERM $!"
else
    exec amr_testing_scripts/run_instances.sh ${ARGS[@]+"${ARGS[@]}"}
fi
