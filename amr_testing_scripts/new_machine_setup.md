# Running the AMR tests

The tests run many test app instances in parallel against one database, for a given number of seconds.
There are four test types, one per database:

| Test type | Database |
|---|---|
| `standalone` | Standalone database (one proxy endpoint), no TLS |
| `standalone_tls` | Standalone database with TLS |
| `cluster` | Database with the OSS cluster API, no TLS |
| `cluster_tls` | Database with the OSS cluster API and TLS |

Each test type runs on its own, so the databases can be in different clusters.
All settings are in one file, `amr_testing_scripts/.env_vars`, with one section per test type.
You fill in only the sections of the test types you run.

## 1. Initial setup

Do this once per machine.
The machine needs git, make and network access to the databases.
Linux with apt or dnf, and macOS with Homebrew, are supported.

Clone the repo:

```bash
git clone --branch ps_add_amr_testing_scripts https://github.com/redis-developer/redis-py-test-app.git
```

```bash
cd redis-py-test-app
```

Install Python 3.11 when it is missing. This can ask for your sudo password:

```bash
make install-python311
```

Create the virtualenv in `venv/` and install the dependencies, including the pinned redis-py version:

```bash
make install-deps-venv
```

Create the settings file. It holds passwords, so only you can read it, and git ignores it:

```bash
cp amr_testing_scripts/.env_vars_template amr_testing_scripts/.env_vars && chmod 600 amr_testing_scripts/.env_vars
```

### The settings file

**Every setting in this guide goes in `amr_testing_scripts/.env_vars`. Open it in any text editor.**

The file has one section per test type. Each test type below names the settings to fill in.

Rules for the file:

- The script reads the file as shell code: write `NAME="value"` with no spaces around `=`.
- Put passwords in single quotes, for example `STANDALONE_PASSWORD='abc$123'`. Then characters such as `$` stay as they are.
- A value left empty falls back to the app's default.

### Common settings

The `Common` section at the top applies to every test type. The defaults work, so change them only when needed.

| Setting | Default | Meaning |
|---|---|---|
| `ADDRESS_VARIANTS` | `private_ip external_ip private_hostname external_hostname` | Every test runs once per variant, all variants in parallel. Each variant connects to its own HOST and PORT, set per test type. A variant without a HOST or PORT is skipped, so fill in only the addresses you have. |
| `INSTANCES` | `sync:basic_rw sync:high_throughput` | The instances that every test starts for each variant. |
| `PYTHON` | `venv/bin/python3` | The virtualenv from the setup. |

Further down, the `App settings` section has these:

| Setting | Default | Meaning |
|---|---|---|
| `SOCKET_TIMEOUT` | `0.4` | Seconds. Set `"2"` when the machine is far from the databases: on a slow link, client creation can time out. |
| `MAINT_NOTIFICATIONS_ENABLED` | `auto` | `auto` uses maintenance notifications when the server supports them. `True` fails at startup when it does not. |

## 2. Standalone

Fill in the `Standalone` section of `amr_testing_scripts/.env_vars`:

```bash
STANDALONE_PASSWORD='<password>'
STANDALONE_PRIVATE_IP_HOST="<private ip>"
STANDALONE_PRIVATE_IP_PORT="<port>"
STANDALONE_EXTERNAL_IP_HOST="<external ip>"
STANDALONE_EXTERNAL_IP_PORT="<port>"
STANDALONE_PRIVATE_HOSTNAME_HOST="<internal hostname>"
STANDALONE_PRIVATE_HOSTNAME_PORT="<port>"
STANDALONE_EXTERNAL_HOSTNAME_HOST="<external hostname>"
STANDALONE_EXTERNAL_HOSTNAME_PORT="<port>"
```

Leave the addresses you do not have empty; their instances are skipped.
`STANDALONE_MAINT_ENDPOINT_TYPE` stays `none`.

Run the test. The number is the duration in seconds:

```bash
amr_testing_scripts/run_instances.sh standalone 300
```

## 3. Standalone with TLS

Fill in the `Standalone with TLS` section:

```bash
STANDALONE_TLS_PASSWORD='<password>'
STANDALONE_TLS_PRIVATE_IP_HOST="<private ip>"
STANDALONE_TLS_PRIVATE_IP_PORT="<port>"
STANDALONE_TLS_EXTERNAL_IP_HOST="<external ip>"
STANDALONE_TLS_EXTERNAL_IP_PORT="<port>"
STANDALONE_TLS_PRIVATE_HOSTNAME_HOST="<internal hostname>"
STANDALONE_TLS_PRIVATE_HOSTNAME_PORT="<port>"
STANDALONE_TLS_EXTERNAL_HOSTNAME_HOST="<external hostname>"
STANDALONE_TLS_EXTERNAL_HOSTNAME_PORT="<port>"
```

Then set `TLS_CA_CERTS` in the `TLS` section, as described in [TLS certificates](#tls-certificates).

Run the test:

```bash
amr_testing_scripts/run_instances.sh standalone_tls 300
```

## 4. Cluster

Fill in the `Cluster` section. This is the database with the OSS cluster API:

```bash
CLUSTER_PASSWORD='<password>'
CLUSTER_PRIVATE_IP_HOST="<private ip>"
CLUSTER_PRIVATE_IP_PORT="<port>"
CLUSTER_EXTERNAL_IP_HOST="<external ip>"
CLUSTER_EXTERNAL_IP_PORT="<port>"
CLUSTER_PRIVATE_HOSTNAME_HOST="<internal hostname>"
CLUSTER_PRIVATE_HOSTNAME_PORT="<port>"
CLUSTER_EXTERNAL_HOSTNAME_HOST="<external hostname>"
CLUSTER_EXTERNAL_HOSTNAME_PORT="<port>"
```

The address is where the client starts. The cluster then tells the client which node addresses to use.
`CLUSTER_MAINT_ENDPOINT_TYPE` stays empty, so redis-py detects it.

Run the test:

```bash
amr_testing_scripts/run_instances.sh cluster 300
```

## 5. Cluster with TLS

Fill in the `Cluster with TLS` section:

```bash
CLUSTER_TLS_PASSWORD='<password>'
CLUSTER_TLS_PRIVATE_IP_HOST="<private ip>"
CLUSTER_TLS_PRIVATE_IP_PORT="<port>"
CLUSTER_TLS_EXTERNAL_IP_HOST="<external ip>"
CLUSTER_TLS_EXTERNAL_IP_PORT="<port>"
CLUSTER_TLS_PRIVATE_HOSTNAME_HOST="<internal hostname>"
CLUSTER_TLS_PRIVATE_HOSTNAME_PORT="<port>"
CLUSTER_TLS_EXTERNAL_HOSTNAME_HOST="<external hostname>"
CLUSTER_TLS_EXTERNAL_HOSTNAME_PORT="<port>"
```

Then set `TLS_CA_CERTS`, as described in [TLS certificates](#tls-certificates).

Run the test:

```bash
amr_testing_scripts/run_instances.sh cluster_tls 300
```

### TLS certificates

The TLS test types verify the server certificate.
The hostname check is on, except for an IP address, which never matches the certificate name.

`TLS_CA_CERTS` in the `TLS` section of the settings file tells the test which CA to trust:

- **Public certificate, for example Azure Managed Redis:** leave `TLS_CA_CERTS` empty. The test then uses the system CA store.
  If the check still fails with `CERTIFICATE_VERIFY_FAILED`, the machine has no usable system CA store.
  Set `TLS_CA_CERTS` to the CA bundle of the virtualenv, which this command prints:

  ```bash
  venv/bin/python3 -m certifi
  ```

- **Self-signed certificate, for example a Redis Enterprise cluster:** save the cluster's proxy certificate to a file, and set `TLS_CA_CERTS` to its path.
  To print the certificate:

  ```bash
  curl -sk -u '<cluster user>:<cluster password>' https://<cluster fqdn>:9443/v1/cluster/certificates | python3 -c 'import json, sys; print(json.load(sys.stdin)["proxy_cert"])'
  ```

  For a cluster database checked by hostname, the database needs `oss_cluster_api_preferred_endpoint_type` set to `hostname`.
  The cluster then gives the client node names that match the certificate.

## 6. Run and read the results

Before a long test, check the connection with a 10-second run, for example:

```bash
amr_testing_scripts/run_instances.sh standalone_tls 10
```

A run:

- Prints one `Skipping ...` line for each address variant that has no address.
- Starts the instances and prints `Run <run id> -> <run folder>`.
  The run id is the start time, for example `20261208_164512`.
  To add a name, put `RUN_ID=<name>` before the command, for example `RUN_ID=failover_1 amr_testing_scripts/run_instances.sh cluster 600`.
- Stays in the foreground until the duration ends. Ctrl-C stops it early and stops every instance gracefully.
  Over SSH, run it inside `tmux` or `screen`, so the test keeps going when the connection drops.
- At the end, prints a table with one row per instance: exit code, commands, failures, throughput, latency, reconnections, and WARNING and ERROR counts.

The run folder is `logs/runs/<run id>/`. It contains:

| File | Content |
|---|---|
| `summary.md` | The table, with one row per instance and one column per `summary.json` field |
| `summary.csv` | The same table for spreadsheets |
| `run_info.txt` | Test type, duration, start and end time, test app commit, redis-py version, address variants, skipped variants and instances |
| `<test type>/<variant>/<NN>_sync_<workload>/` | One folder per instance: `app.log`, `stdout.log`, `summary.json`, `command.txt` and `exit_code` |

To print the table again:

```bash
venv/bin/python3 amr_testing_scripts/summarize_run.py logs/runs/<run id>
```

### Maintenance notifications

The server sends maintenance notifications only when they are enabled on its cluster:
`client_maint_notifications` for standalone databases, and `oss_cluster_client_maint_notifications` for databases with the OSS cluster API.

When they are off, the `app.log` of each instance has this line, and the test runs without them:

```
Failed to enable maintenance notifications: unknown subcommand 'MAINT_NOTIFICATIONS'
```

To check:

```bash
grep -h "maintenance notifications" logs/runs/<run id>/*/*/*/app.log | sort -u
```

`rladmin_commands.md` in this folder lists the rladmin commands that trigger maintenance on a Redis Enterprise cluster.

## Troubleshooting

| Problem | Fix |
|---|---|
| The script prints its usage text | The test type or the duration is missing or wrong. Use `run_instances.sh <test type> <seconds>`, for example `run_instances.sh cluster 300`. |
| `.env_vars not found` | Create the settings file (step 1). |
| `nothing to run` | The test type has no address. Fill in at least one `<TEST TYPE>_<VARIANT>_HOST` and `_PORT`. |
| An instance exits with code 1 and 0 commands | Read the `Error:` line at the end of its `stdout.log`. `NOAUTH` or `WRONGPASS` means a wrong or missing password. |
| `CERTIFICATE_VERIFY_FAILED` | See [TLS certificates](#tls-certificates). |
| `Timeout reading from ...` while creating the client | The link is slow. Set `SOCKET_TIMEOUT="2"`. |
| `unknown subcommand 'MAINT_NOTIFICATIONS'` and exit code 1 | `MAINT_NOTIFICATIONS_ENABLED` is `True` but the server has notifications off. Set it to `auto`, or turn them on (see [Maintenance notifications](#maintenance-notifications)). |
| `TLS_CA_CERTS file ... not found` | Fix the path, or leave `TLS_CA_CERTS` empty for a public certificate. |
