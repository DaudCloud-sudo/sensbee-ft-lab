# postgres-ft: database fault tolerance proposal

Lab-only proposal for SensBee's PostgreSQL layer. Results: [docs/results/2026-12-15-postgres-ft.md](../../docs/results/2026-12-15-postgres-ft.md).

| Path | What it is | Tested |
| --- | --- | --- |
| [`migrations/20261215120000_fault_tolerance.up.sql`](migrations/20261215120000_fault_tolerance.up.sql) / [`.down.sql`](migrations/20261215120000_fault_tolerance.down.sql) | `ingest_id` + unique index on existing tables, `row_seq`, per-sensor lock for INCREMENTAL and ring buffer | Yes: `tests/test-migration.sh`, lab `db-incremental-race --prepared` |
| [`tests/test-migration.sh`](tests/test-migration.sh) | Each bug on the official schema, then after the migration, then down/up (throwaway container) | — |
| [`tests/migration-cost.sh`](tests/migration-cost.sh) | Lock time of the migration by table size | — |
| [`patroni/`](patroni/) | Level 2: 3 × PostgreSQL 17 + Patroni, 3 × etcd, HAProxy; `failover-test.sh` runs four faults under a writer | Yes |
| [`ha/cloudnativepg-cluster.yaml`](ha/cloudnativepg-cluster.yaml) | Level 3 draft for Kubernetes | No |
| [`mqtt/mosquitto-persistence.conf`](mqtt/mosquitto-persistence.conf) | Broker persistence needed for the QoS 1 MQTT fix | No |

```bash
proposals/postgres-ft/tests/test-migration.sh          # needs only Docker and source/ (scripts/setup.sh)
proposals/postgres-ft/patroni/failover-test.sh         # ~4 min; own Compose project, removed afterwards
bash ./run.sh db-kill [--retry]                         # lab tests: db-kill, db-mqtt-outage, db-pool-starvation,
bash ./run.sh db-incremental-race [--prepared]          #   db-incremental-race (see tests/lab-tests/test_db_faults.py)
```
