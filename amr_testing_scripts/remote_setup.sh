#!/usr/bin/env bash
# Set up the test app on a machine, ready for amr_testing_scripts/remote_run.sh.
#
# Usage:
#   ./remote_setup.sh
#
# Examples:
#   ./remote_setup.sh
#       Installs what is missing, clones or updates the repo, and writes the
#       settings file when it does not exist yet.
#   REWRITE_ENV_VARS=1 ./remote_setup.sh
#       Also rewrites the settings file from the settings below. The old file
#       is kept as .env_vars.bak.
#
# The script needs only itself: copy it to the machine, edit the settings
# below, and run it. It does not start a run. Each setup:
#   1. installs git and make with apt or dnf when they are missing,
#   2. clones the repo into WORK_DIR, or updates an existing clone,
#   3. runs "make install-python311", which installs Python 3.11 when it is
#      missing, and "make install-deps-venv", which creates WORK_DIR/venv and
#      installs requirements.txt into it,
#   4. writes WORK_DIR/amr_testing_scripts/.env_vars from .env_vars_template
#      and ENV_VARS_OVERRIDES, and the TLS CA file, when the settings file does
#      not exist yet or REWRITE_ENV_VARS is 1.
# Installing system packages needs root or sudo. All Python packages go into
# the venv; the system Python is left unchanged.
#
# Then start runs with WORK_DIR/amr_testing_scripts/remote_run.sh. Edit
# WORK_DIR/amr_testing_scripts/.env_vars between runs to change the run
# settings; running this script again keeps those edits.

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
"") ;;
-h | --help) usage ;;
*) die "remote_setup.sh takes no arguments; start runs with amr_testing_scripts/remote_run.sh" ;;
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
# owner can read it. An existing file may hold edits made between runs, so it
# is kept unless REWRITE_ENV_VARS is 1.
ENV_VARS_FILE="$WORK_DIR/amr_testing_scripts/.env_vars"
if [ -f "$ENV_VARS_FILE" ] && [ "${REWRITE_ENV_VARS:-0}" != 1 ]; then
    echo "Kept the existing $ENV_VARS_FILE; set REWRITE_ENV_VARS=1 to rewrite it"
else
    [ ! -f "$ENV_VARS_FILE" ] || mv "$ENV_VARS_FILE" "$ENV_VARS_FILE.bak"
    rm -f amr_testing_scripts/tls_ca.pem
    if [ -n "$TLS_CA_CERT_PEM" ]; then
        echo "$TLS_CA_CERT_PEM" >amr_testing_scripts/tls_ca.pem
    fi
    (
        umask 077
        {
            cat amr_testing_scripts/.env_vars_template
            echo
            echo "# Overrides from amr_testing_scripts/remote_setup.sh"
            # The Makefile creates the venv in venv/
            echo 'PYTHON="venv/bin/python3"'
            if [ -n "$TLS_CA_CERT_PEM" ]; then
                echo 'TLS_CA_CERTS="amr_testing_scripts/tls_ca.pem"'
            fi
            echo "$ENV_VARS_OVERRIDES"
        } >"$ENV_VARS_FILE"
    )
    echo "Wrote $ENV_VARS_FILE"
fi

cat <<EOF

Setup done.
  settings:  $ENV_VARS_FILE
             (edit it between runs; each run reads it when it starts)
  run:       $WORK_DIR/amr_testing_scripts/remote_run.sh [<run_instances.sh arguments>]
  detached:  DETACH=1 RUN_ID=<name> $WORK_DIR/amr_testing_scripts/remote_run.sh
EOF
