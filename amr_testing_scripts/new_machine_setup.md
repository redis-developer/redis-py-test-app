# Running the test app on a new machine

This guide explains how to run many test app instances on a fresh Linux machine (apt or dnf based) against one Redis Enterprise environment.
`remote_run.sh` does most of the work: you edit one file, copy it to the machine and run it.

On each run, `remote_run.sh` does these steps:

1. Installs git and make when they are missing.
2. Clones the repo into `WORK_DIR`, or updates the clone that is already there.
3. Installs Python 3.11 when it is missing, then creates `venv/` and installs `requirements.txt` into it.
4. Writes `amr_testing_scripts/.env_vars` from `.env_vars_template` and your overrides.
5. Starts `amr_testing_scripts/run_instances.sh`.

## 1. Make a private copy of the run script

You put passwords in this file, so edit a copy outside the repo.
From the repo root:

```bash
cp amr_testing_scripts/remote_run.sh ~/remote_run.sh
```

## 2. Edit the settings at the top of `~/remote_run.sh`

| Setting | Value |
|---|---|
| `REPO_REF` | The branch or tag to run. The default is `main`. |
| `WORK_DIR` | Where the repo is cloned on the machine. The default is `$HOME/redis-py-test-app`. |
| `RUN_ARGS` | The `run_instances.sh` arguments. The default `all` starts the standalone and the cluster instances. |
| `INSTALL_PACKAGES` | Set to `0` to never install system packages. |

Then fill in `ENV_VARS_OVERRIDES`, between `cat <<'EOF'` and `EOF`:

```bash
STANDALONE_PASSWORD='<standalone db password>'
CLUSTER_PASSWORD='<cluster db password>'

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

DURATION="300"
```

### Passwords

- Set one password for each database: `STANDALONE_PASSWORD` and `CLUSTER_PASSWORD`.
- All address variants of a topology use that topology's password, because the variants are different addresses of the same database.
- Keep the single quotes around the passwords, and keep the quotes around `'EOF'`. Then characters such as `$` and `` ` `` in a password stay as they are.
- Each instance gets its password in the `REDIS_PASSWORD` environment variable. The password does not appear in `command.txt` or in `ps`.
- The app authenticates as the `default` user. Named ACL users are not supported.

### Addresses

- Every variant in `ADDRESS_VARIANTS` needs a HOST and a PORT for both databases.
  If one is missing, the script stops before it starts any instance.
- To test fewer variants, remove them from `ADDRESS_VARIANTS`.

### Duration

`DURATION` is in seconds.
Make it long enough to cover the maintenance operation that you trigger in step 5.

### Optional settings

Add these lines to `ENV_VARS_OVERRIDES` when you need them:

| Line | Effect |
|---|---|
| `ASYNC_WORKLOADS="TRUE"` | Also starts the async instances. With 4 variants, this starts 32 instances instead of 16. |
| `OTEL_ENDPOINT="<collector host>:4317"` | Sends metrics to an OpenTelemetry collector. Without a collector, each instance takes about 15 s longer to exit. |
| Any other setting | Every setting from `.env_vars_template` can be added, for example `KEY_RANGE`, `VALUE_SIZE`, `THREADS_PER_CLIENT` or `SOCKET_TIMEOUT`. |

## 3. Copy the script to the machine

```bash
scp ~/remote_run.sh <host>:
```

```bash
ssh <host> chmod +x remote_run.sh
```

## 4. Start the run

```bash
ssh -t <host> 'DETACH=1 RUN_ID=<run_name> ./remote_run.sh'
```

- The first run installs git, make and Python 3.11 when they are missing, so it can ask for your sudo password. `-t` lets it ask.
- With `DETACH=1`, the instances run in the background and keep running after you log out.
  The script prints the log path and a `kill -TERM <pid>` command that stops the run. Save both.
- The run id names the results folder and the log. It always starts with the start time.
  `RUN_ID` adds a name after it: `RUN_ID=failover_1` gives a run id such as `20261207_164512_failover_1`.
  Without `RUN_ID`, the run id is only the start time.
- The script prints the run id. Use it as `<run_id>` in the commands below.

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

## 6. Read the results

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

## 7. Run again

Run step 4 again with a new `RUN_ID`.
The script updates the clone and installs only what changed.

To change a setting, edit `~/remote_run.sh`, then copy it again (step 3).

## Troubleshooting

| Problem | Fix |
|---|---|
| The clone fails with an authentication error | `REPO_URL` uses HTTPS. For a private repo, set `REPO_URL` to the SSH URL and connect with `ssh -A` so the machine can use your SSH key. |
| `<WORK_DIR> has local changes` | Files in the clone on the machine were edited. Commit or discard the changes. `amr_testing_scripts/.env_vars` is ignored by git, so it does not count. |
| `<TOPOLOGY>_<VARIANT>_HOST and ..._PORT must be set` | A variant in `ADDRESS_VARIANTS` has no HOST or PORT. Add them or remove the variant. |
| `<TOPOLOGY>_INSTANCES has only async instances` | Set `ASYNC_WORKLOADS="TRUE"` or add sync instances to the list. |

The generated `amr_testing_scripts/.env_vars` on the machine holds the passwords.
Only your user can read it.
