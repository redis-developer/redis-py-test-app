# rladmin commands used by the fault injector

This file lists the rladmin commands that the fault injector runs for each effect and trigger.
Use them to reproduce a scenario by hand on a Redis Enterprise cluster.

The fault injector runs every command on the cluster master node as `sudo -in rladmin <command>`.
Run them the same way: open a shell on the master node, then run each command below.

## Placeholders

Replace these values before you run a command:

| Placeholder | Meaning | How to find it |
|---|---|---|
| `<bdb>` | Database id | `rladmin status databases` |
| `<shard_id>` | Shard id, the number only (`2`, not `redis:2`) | `rladmin status shards db db:<bdb>` |
| `<master_shard_id>` | Id of a master shard of the database | `rladmin status shards db db:<bdb>` (role `master`) |
| `<src>` | Source node id | `rladmin status nodes` |
| `<target>` | Target node id | `rladmin status nodes` |
| `<endpoint_id>` | Endpoint id without the `endpoint:` prefix, for example `5:1` | `rladmin status endpoints` |
| `<proxy_node>` | Node that serves the endpoint now | `rladmin status endpoints` (column `NODE`) |

---

## Standalone databases (`/topology-change-standalone`)

These scenarios use a database without OSS cluster mode and with one proxy endpoint.

### Effect `data_movement_conn_drop`

#### Trigger `maintenance_mode`

Put the node with the most master shards into maintenance mode.
Its shards move away and the endpoint rebinds.

```bash
rladmin node <src> maintenance_mode on
```

#### Trigger `endpoint_rebind`

1. Find the node that serves the endpoint:

   ```bash
   rladmin status endpoints
   ```

2. Move every master shard that is not on the target node to the target node.
   The target node must not be the proxy node.
   Run this once per shard:

   ```bash
   rladmin migrate shard <shard_id> target_node <target>
   ```

3. Apply the `single` policy again, so the proxy moves to the target node:

   ```bash
   rladmin bind endpoint <endpoint_id> policy single
   ```

### Effect `data_movement_no_conn_drop`

#### Trigger `migrate`

Move each master shard from the source node to the target node.
Run this once per master shard on the source node:

```bash
rladmin migrate shard <shard_id> target_node <target>
```

#### Trigger `reshard`

No rladmin command.
The fault injector uses the `reshard()` helper from `rs_test_helpers` instead.

#### Trigger `failover`

The database needs replication.

```bash
rladmin failover db db:<bdb> shard <master_shard_id>
```

### Effect `conn_drop`

#### Trigger `endpoint_rebind`

Move the proxy to another node without moving data.

1. Find the node that serves the endpoint:

   ```bash
   rladmin status endpoints
   ```

2. Exclude that node from the endpoint:

   ```bash
   rladmin bind endpoint <endpoint_id> exclude <proxy_node>
   ```

### Effect `dns_resolution_change`

#### Trigger `endpoint_rebind`

1. Find the node that serves the endpoint:

   ```bash
   rladmin status endpoints
   ```

2. Spread the endpoint across all master nodes:

   ```bash
   rladmin bind endpoint <endpoint_id> policy all-master-shards
   ```

3. Exclude the node that served the endpoint, so connected clients get `MOVING`:

   ```bash
   rladmin bind endpoint <endpoint_id> exclude <proxy_node>
   ```

---

## OSS cluster databases (`/slot-migrate`)

These scenarios use a database with OSS cluster mode.

### Trigger `migrate`

#### Effects `remove-add` and `remove`

Move every shard from the source node to the target node.
Run this once per shard on the source node:

```bash
rladmin migrate shard <shard_id> target_node <target>
```

- For `remove-add`, the target node has no shards of the database.
- For `remove`, the target node already has shards of the database.

#### Effects `add` and `slot-shuffle`

Move one shard from the source node to the target node:

```bash
rladmin migrate shard <shard_id> target_node <target>
```

- For `add`, the target node has no shards of the database.
- For `slot-shuffle`, the target node already has shards of the database.

### Trigger `maintenance_mode`

#### Effects `remove-add` and `remove`

Put a node that has shards of the database into maintenance mode:

```bash
rladmin node <src> maintenance_mode on
```

### Trigger `failover`

#### Effects `remove-add`, `remove`, `add` and `slot-shuffle`

The database needs replication.

```bash
rladmin failover db db:<bdb> shard <master_shard_id>
```

### Trigger `reshard` (Atomic Slot Migration)

#### Effects `slot-shuffle`, `add` and `remove`

No rladmin command. The fault injector uses the REST API:

- `slot-shuffle`: `POST /v1/bdbs/<bdb>/actions/migrate_slots`
- `add`: increases `shards_count` by 1
- `remove`: decreases `shards_count` by 1

---

## Cleanup after maintenance mode

Maintenance mode sets `max_listeners` to 0 on the node.
Turning maintenance mode off does not restore it, so the node cannot host a proxy afterwards.

With `automatically_clean_mm=true`, the fault injector does not use rladmin.
It waits 10 seconds, then restores the node through the REST API:

```bash
curl -k -u '<user>:<password>' -X PUT \
  -H 'Content-Type: application/json' \
  -d '{"accept_servers": true, "max_listeners": 100}' \
  https://<cluster_fqdn>:9443/v1/nodes/<src>
```
