# PostgreSQL fault tolerance: tests, fixes and the HA trial — 15 December 2026

> Scenario numbers S1–S16 refer to the first analysis doc; the 13 tests are F1–F13 ([docs/tests.md](../tests.md)).

Short version for the meeting: [2026-12-15-postgres-ft-summary.md](2026-12-15-postgres-ft-summary.md).

Lab only. Official SensBee `eb132d6b` versus the minimal-fix prototype (`minimal-fix-d83f1c8f5b47`) and the proposed
migration [`20261215120000_fault_tolerance`](../../proposals/postgres-ft/migrations/). These runs were on **Docker Desktop
on macOS** (a 7.75 GiB VM), not the RHEL VM; `variant.txt` in each evidence folder says which build ran.
Nothing in the official project was changed.

## Result

| Test | What it does | Official | With the fix | Evidence |
| --- | --- | --- | --- | --- |
| `db-kill` (S10) | PostgreSQL SIGKILLed for 5 s under 10 readings/s, client sends once | Backend survives, pool reconnects alone, 0 acknowledged readings lost. 52 honest HTTP 500 (lost unless the client retries); **1 reading timed out but was stored** (outcome unknown to the client) | — | [Cdj7eI9B](../../evidence/db-kill-Cdj7eI9B) |
| `db-kill --retry` | Same, client resends with the same `ingest_id` for 30 s | 200 of 200 stored, but **reading 51 stored twice** | **PASS: 200 of 200 exactly once**, errors in < 94 ms instead of a 3 s timeout | [w5UoirRn](../../evidence/db-kill-retry-w5UoirRn) → [ckFK6eX5](../../evidence/db-kill-retry-ckFK6eX5) |
| `db-incremental-race` | 100 concurrent +1 readings into an INCREMENTAL column | **All 100 got HTTP 200, final total 17 instead of 100** | Migration on existing tables: **PASS, total 100** ([LiNaG83V](../../evidence/db-incremental-race-prepared-LiNaG83V)). New table without `row_seq`: 89 ([4ebPXCKl](../../evidence/db-incremental-race-4ebPXCKl)), so the backend must add `row_seq` on create | [L08NFGJ6](../../evidence/db-incremental-race-L08NFGJ6) |
| `db-mqtt-outage` (issue 4) | MQTT readings before, during and after a 10 s DB outage, publisher QoS 1 | 5/5 before, **0/20 during: all silently lost** (broker had acknowledged them), 5/5 after: the subscriber recovers by itself | Not fixed yet: needs QoS 1 subscription + ack after commit (Yasir) | [PMBcw08b](../../evidence/db-mqtt-outage-PMBcw08b) |
| `db-pool-starvation` (issue 5) | Open live-event WebSockets, then ingest one reading | 0/10/18 sockets: ingest 2–3 ms. **20 sockets: ingest HTTP 500 after 30.0 s; health check still 200.** Recovers when the sockets close | Not fixed yet: separate listener pool or one shared listener (Chandar) | [wfoZIzn3](../../evidence/db-pool-starvation-wfoZIzn3) |
| Migration test | Throwaway PostgreSQL 17: each bug on the official schema, then after the migration, then down and up again | 5 bugs shown: race total 1/20, batch total 2/3, ring buffer keeps 1,2,3 instead of 3,4,5, concurrent ring buffer keeps 10/3 rows, retry stores 2 rows | **PASS, 0 failures** (3 of 3 runs before recording) | [8KVAtEUA](../../evidence/db-migration-8KVAtEUA) |
| Migration cost | Time per step on one sensor table | — | 100 k rows: 0.14 s · 1 M: 0.68 s · **5 M rows (394 MB): 3.2 s** with the table locked. `ingest_id` alone is instant; the index and the `row_seq` rewrite scale linearly | [lYleaM65](../../evidence/db-migration-cost-lYleaM65) |
| Patroni trial (level 2) | 3 × PostgreSQL 17 + Patroni, 3 × etcd, HAProxy; 20 writes/s for 110 s through four faults | — | **PASS: 2,201 acknowledged, 2,201 stored, 0 lost, never two primaries.** Kill sync standby or one etcd node: no pause. **Kill primary or isolate it: 20 s write pause** | [ZROeTcNA](../../evidence/db-patroni-failover-ZROeTcNA) |
| Patroni with ttl 6 | Same, faster settings | — | Still 20 s: **Patroni raises `ttl` to its minimum of 20 s**. FAIL only because the isolated old primary had not rejoined 2 min later (open point) | [d9hY2ep0](../../evidence/db-patroni-failover-ttl6-d9hY2ep0) |

## What the migration changes

| # | Change | Fixes |
| --- | --- | --- |
| 1 | `ingest_id text` + `UNIQUE (data_key, ingest_id)` on every existing data table: exactly what the prototype creates for new tables | Prototype open point "existing tables need the column"; duplicates on retry (S7, S9, S10, S13) |
| 2 | `row_seq` identity column; the INCREMENTAL trigger draws it again **after** taking the lock and reads the previous total by `row_seq` | Lost updates (issue 2). `created_at` is the transaction *start*, so a transaction that started first but locked later looked older than the total it built on |
| 3 | Per-sensor `pg_advisory_xact_lock` in the INCREMENTAL trigger and the count ring buffer; ring-buffer keys in fixed order | Concurrent inserts (issues 2, 8) |
| 4 | Down migration restores the 20261116 definitions verbatim | Reversible |

For the merge request to SensBee, `create_sensor_entity` must also call `ft_prepare_data_table(table)` (one line next to the
prototype's `CREATE UNIQUE INDEX`), otherwise new INCREMENTAL sensors keep the lost-update bug (the 89/100 run).

## Database HA: alternatives

| Option | Failover (measured or typical) | RPO | Pros | Cons | Verdict |
| --- | --- | --- | --- | --- | --- |
| Today: one container, daily dump on the same host | Manual; backend reconnects alone once the DB is back (measured) | Up to 24 h; all if the disk dies | Nothing to run | Writes stop; data loss on disk failure | Baseline |
| Level 1: correct writes only (`ingest_id`, migration, timeouts) | Container restart ≈ 3 s to healthy (measured) | Same as today | Small change; makes every later option safe | No second copy of the data | **Do first** (needed by all) |
| Level 2: Patroni + etcd + HAProxy, synchronous standby | **20 s (measured; Patroni minimum ttl)** | **0 (measured)** | Standard PostgreSQL; quorum against split brain; runs in Compose | 7 extra containers; 20 s floor; HAProxy must be redundant | **Recommended** |
| Level 2b: pg_auto_failover | Typically 20–30 s | 0 with sync | 2 nodes + monitor, simpler | The monitor is a single point of failure | Fallback |
| Level 2c: streaming replica + manual `pg_promote()` | Minutes (human) | Seconds (async) | Simplest | No automation, split-brain risk | Not enough alone |
| Level 3: CloudNativePG on Kubernetes ([draft](../../proposals/postgres-ft/ha/cloudnativepg-cluster.yaml)) | Typically ~30 s | 0 with sync | Operator does failover, backups, PITR | Needs Kubernetes; not tested | Later, if the group moves to Kubernetes |

Replication is not backup: every option needs WAL archiving off-host (pgBackRest / WAL-G or the CNPG object store) for point-in-time restore.

## Runs that did not count, and why

Harness errors fixed before the recorded runs: `/proc/meminfo` and the Docker root dir are Linux-only
(`common.py` now has a macOS path); fixture prefix too long; live-events route is under `/api`; `watchdog.sh` used
Linux-only `setsid` and never restarted PostgreSQL (fixed: perl fallback, starts `sb-postgres` too). Patroni script
bugs (member list split on spaces, no wait for a sync standby after a restart) were fixed before
[ZROeTcNA](../../evidence/db-patroni-failover-ZROeTcNA). None of these changed a verdict of an existing test.

## Open points

- Run the official/prototype tests once more on the RHEL VM for like-for-like numbers with earlier results.
- Backend change for new tables (`ft_prepare_data_table` on create), then the migration can go into the stage 1 merge request.
- MQTT: QoS 1 subscription, ack after commit, `ingest_id` from the message. Pool: a separate listener pool.
- Patroni: why the isolated old primary did not rejoin in the ttl-6 run; HAProxy redundancy; three hosts for host failure.
- The lab database in these runs has the migration applied; `scripts/proto.sh off` does not undo it.
