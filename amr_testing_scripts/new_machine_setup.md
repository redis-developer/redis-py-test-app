# Running the test app on a new machine

This guide explains how to run many test app instances on a fresh Linux machine (apt or dnf based) against one Redis Enterprise environment.
Two scripts do most of the work:

- `remote_setup.sh` sets the machine up once. You edit it, copy it to the machine and run it. It does not start a run.
- `remote_run.sh` starts runs. It is in the clone that the setup creates, and you can run it as often as you like.

`remote_setup.sh` does these steps:

1. Installs git and make when they are missing.
2. Clones the repo into `WORK_DIR`, or updates the clone that is already there.
3. Installs Python 3.11 when it is missing, then creates `venv/` and installs `requirements.txt` into it.
4. Writes the settings file `amr_testing_scripts/.env_vars` from `.env_vars_template` and your overrides, and the TLS CA file.
   When the settings file is already there, it keeps it, so your edits on the machine survive.

## 1. Make a private copy of the setup script

You put passwords in this file, so edit a copy outside the repo.
From the repo root:

```bash
cp amr_testing_scripts/remote_setup.sh ~/remote_setup.sh
```

## 2. Edit the settings at the top of `~/remote_setup.sh`

| Setting | Value |
|---|---|
| `REPO_REF` | The branch or tag to run. The default is `main`. |
| `WORK_DIR` | Where the repo is cloned on the machine. The default is `$HOME/redis-py-test-app`. |
| `TLS_CA_CERT_PEM` | The CA certificate for the TLS databases. See [TLS](#tls). |
| `INSTALL_PACKAGES` | Set to `0` to never install system packages. |

Then fill in `ENV_VARS_OVERRIDES`, between `cat <<'EOF'` and `EOF`:

```bash
STANDALONE_PASSWORD='<standalone db password>'
CLUSTER_PASSWORD='<cluster db password>'
STANDALONE_TLS_PASSWORD='<standalone TLS db password>'
CLUSTER_TLS_PASSWORD='<cluster TLS db password>'

ADDRESS_VARIANTS="private_ip external_ip private_hostname external_hostname"

STANDALONE_PRIVATE_IP_HOST="<private ip>"
STANDALONE_PRIVATE_IP_PORT="<port>"
STANDALONE_EXTERNAL_IP_HOST="<external ip>"
STANDALONE_EXTERNAL_IP_PORT="<port>"
STANDALONE_PRIVATE_HOSTNAME_HOST="<internal fqdn>"
STANDALONE_PRIVATE_HOSTNAME_PORT="<port>"
STANDALONE_EXTERNAL_HOSTNAME_HOST="<external fqdn>"
STANDALONE_EXTERNAL_HOSTNAME_PORT="<port>"

CLUSTER_PRIVATE_IP_HOST="<private ip>"
CLUSTER_PRIVATE_IP_PORT="<port>"
CLUSTER_EXTERNAL_IP_HOST="<external ip>"
CLUSTER_EXTERNAL_IP_PORT="<port>"
CLUSTER_PRIVATE_HOSTNAME_HOST="<internal fqdn>"
CLUSTER_PRIVATE_HOSTNAME_PORT="<port>"
CLUSTER_EXTERNAL_HOSTNAME_HOST="<external fqdn>"
CLUSTER_EXTERNAL_HOSTNAME_PORT="<port>"

# The same 8 lines for each TLS database:
# STANDALONE_TLS_<VARIANT>_HOST / _PORT and CLUSTER_TLS_<VARIANT>_HOST / _PORT

DURATION="300"
```

These values become the first version of the settings file on the machine.
You can change any of them there later, between runs (step 6).

### Passwords

- Set one password for each database: `STANDALONE_PASSWORD`, `CLUSTER_PASSWORD`, `STANDALONE_TLS_PASSWORD` and `CLUSTER_TLS_PASSWORD`.
- All address variants of a topology use that topology's password, because the variants are different addresses of the same database.
- Keep the single quotes around the passwords, and keep the quotes around `'EOF'`. Then characters such as `$` and `` ` `` in a password stay as they are.
- Each instance gets its password in the `REDIS_PASSWORD` environment variable. The password does not appear in `command.txt` or in `ps`.
- The app authenticates as the `default` user. Named ACL users are not supported.

### Addresses

- Every variant in `ADDRESS_VARIANTS` needs a HOST and a PORT for every database in `ALL_TOPOLOGIES`.
  If one is missing, the run stops before it starts any instance.
- To test fewer variants, remove them from `ADDRESS_VARIANTS`.

### TLS

A Redis Enterprise database with TLS on rejects plain connections, so TLS runs against two more databases: `standalone_tls` and `cluster_tls`.

- Their instances connect with TLS and verify the server certificate.
- The hostname check is on, except when the host is an IP address, which never matches the certificate name.
- For the cluster TLS database, set `oss_cluster_api_preferred_endpoint_type` to `hostname`.
  The cluster then returns node names that match the certificate.

Paste the CA certificate into `TLS_CA_CERT_PEM`, between its `cat <<'EOF'` and `EOF` lines.
The cluster's proxy certificate works as the CA. To print it:

```bash
curl -sk -u '<cluster user>:<cluster password>' https://<cluster fqdn>:9443/v1/cluster/certificates | python3 -c 'import json, sys; print(json.load(sys.stdin)["proxy_cert"])'
```

Without TLS databases, leave `TLS_CA_CERT_PEM` empty and add `ALL_TOPOLOGIES="standalone cluster"` to `ENV_VARS_OVERRIDES`.

### Duration

`DURATION` is in seconds.
Make it long enough to cover the maintenance operation that you trigger in step 5.

### Optional settings

Add these lines to `ENV_VARS_OVERRIDES` when you need them:

| Line | Effect |
|---|---|
| `ASYNC_WORKLOADS="TRUE"` | Also starts the async instances. With 4 topologies and 4 variants, this starts 64 instances instead of 32. |
| `OTEL_ENDPOINT="<collector host>:4317"` | Sends metrics to an OpenTelemetry collector. Without a collector, each instance takes about 15 s longer to exit. |
| Any other setting | Every setting from `.env_vars_template` can be added, for example `KEY_RANGE`, `VALUE_SIZE`, `THREADS_PER_CLIENT` or `SOCKET_TIMEOUT`. |

## 3. Set up the machine

Copy the setup script to the machine:

```bash
scp ~/remote_setup.sh <host>:
```

```bash
ssh <host> chmod +x remote_setup.sh
```

Run it:

```bash
ssh -t <host> ./remote_setup.sh
```

- The first setup installs git, make and Python 3.11 when they are missing, so it can ask for your sudo password. `-t` lets it ask.
- At the end it prints the settings file path and the commands that start a run.

## 4. Start a run

```bash
ssh <host> 'DETACH=1 RUN_ID=<run_name> redis-py-test-app/amr_testing_scripts/remote_run.sh'
```

- Without arguments, the run starts every topology in `ALL_TOPOLOGIES`.
  To run less, pass the `run_instances.sh` arguments, for example `cluster_tls`, or `cluster async:basic_rw:3`.
- With `DETACH=1`, the instances run in the background and keep running after you log out.
  The script prints the log path and a `kill -TERM <pid>` command that stops the run. Save both.
- The run id names the results folder and the log. It always starts with the start time.
  `RUN_ID` adds a name after it: `RUN_ID=failover_1` gives a run id such as `20261207_164512_failover_1`.
  Without `RUN_ID`, the run id is only the start time.
- The script prints the run id. Use it as `<run_id>` in the commands below.
- Every run gets its own run id, folder and log, so you can start the next run when one ends, or several at once.

Follow the progress:

```bash
ssh <host> tail -f redis-py-test-app/logs/remote_run_<run_id>.log
```

## 5. Trigger the maintenance operation

Trigger the operation while the instances run.
`rladmin_commands.md` in this folder lists the rladmin commands for each effect and trigger.

1. Open a shell on the Redis Enterprise master node.
2. Run the commands for the effect and the trigger that you want to test, as `sudo -in rladmin <command>`.
3. After maintenance mode, also run the cleanup at the end of `rladmin_commands.md`.

## 6. Change the settings between runs

Each run reads `redis-py-test-app/amr_testing_scripts/.env_vars` on the machine when it starts.
Edit it to change the next run; runs that are already going are not affected.

```bash
ssh -t <host> nano redis-py-test-app/amr_testing_scripts/.env_vars
```

The overrides from `remote_setup.sh` are at the end of the file, and the last value of a setting wins.
For example, change `DURATION`, `ADDRESS_VARIANTS`, `ASYNC_WORKLOADS` or an instance list, then start the next run (step 4).

To keep several setups side by side, copy the file, edit the copy and pass it as `ENV_VARS_FILE`:

```bash
ssh <host> cp redis-py-test-app/amr_testing_scripts/.env_vars redis-py-test-app/amr_testing_scripts/.env_vars_long
```

```bash
ssh <host> 'ENV_VARS_FILE=amr_testing_scripts/.env_vars_long DETACH=1 RUN_ID=long redis-py-test-app/amr_testing_scripts/remote_run.sh'
```

Files named `.env_vars*` are ignored by git, so the copies do not block the next setup.

To go back to the values in `~/remote_setup.sh`, copy it to the machine again (step 3) and rewrite the settings file.
The old file is kept as `.env_vars.bak`:

```bash
ssh -t <host> REWRITE_ENV_VARS=1 ./remote_setup.sh
```

## 7. Read the results

The run stops by itself after `DURATION`.
At the end, the log has a summary table with one row per instance.

The run folder also gets the same data as files, with one row per instance and one column per `summary.json` field:

| File | Content |
|---|---|
| `summary.md` | Markdown table, easy to read in an editor preview |
| `summary.csv` | The same table for spreadsheets |
| `run_info.txt` | Run id, start and end time, test app commit, redis-py version, address variants and instance lists |

To stop the run early:

```bash
ssh <host> kill -TERM <pid>
```

To print the summary table again and rewrite `summary.md` and `summary.csv`:

```bash
ssh <host> 'cd redis-py-test-app && venv/bin/python3 amr_testing_scripts/summarize_run.py logs/runs/<run_id>'
```

To copy the results to your machine:

```bash
scp -r <host>:redis-py-test-app/logs/runs/<run_id> .
```

Each instance writes to its own folder, `<topology>/<variant>/<NN>_<sync|async>_<workload>/`:

| File | Content |
|---|---|
| `app.log` | App log |
| `stdout.log` | App stdout and stderr |
| `summary.json` | Final test summary |
| `command.txt` | App command line |
| `exit_code` | App exit code |

## 8. Update the test app

To get a newer version of the branch, run the setup again (step 3).
It updates the clone and installs only what changed, and keeps your settings file.

## Troubleshooting

| Problem | Fix |
|---|---|
| The clone fails with an authentication error | `REPO_URL` uses HTTPS. For a private repo, set `REPO_URL` to the SSH URL and connect with `ssh -A` so the machine can use your SSH key. |
| `<WORK_DIR> has local changes` | Files in the clone on the machine were edited. Commit or discard the changes. Files named `.env_vars*` are ignored by git, so they do not count. |
| `.env_vars not found; run remote_setup.sh first` | The machine is not set up yet, or `ENV_VARS_FILE` points at a missing file. Run step 3 or fix the path. |
| `<TOPOLOGY>_<VARIANT>_HOST and ..._PORT must be set` | A variant in `ADDRESS_VARIANTS` has no HOST or PORT. Add them or remove the variant. |
| `TLS_CA_CERTS must be set` | `ALL_TOPOLOGIES` has a TLS topology but `TLS_CA_CERT_PEM` is empty. Paste the CA certificate, or remove the TLS topologies. |
| `<TOPOLOGY>_INSTANCES has only async instances` | Set `ASYNC_WORKLOADS="TRUE"` or add sync instances to the list. |

The settings file on the machine holds the passwords.
Only your user can read it.
