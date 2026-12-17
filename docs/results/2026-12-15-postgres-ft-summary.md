# SensBee PostgreSQL fault tolerance: test cases and proposed design

Summary for the meeting, 15 December 2026. Full write-up with evidence: [2026-12-15-postgres-ft.md](2026-12-15-postgres-ft.md).

SensBee's single PostgreSQL loses no reading it has confirmed, but it stores retried readings twice, corrupts
running totals under parallel writes, and stops all writes when it fails. A migration fixes the data errors, and a
three-node Patroni cluster kept all 2,201 confirmed writes through four faults, with a 20 s write pause.

## Test cases

Each test breaks the database on purpose, then reads the table back and counts lost and doubled readings. All runs
used an isolated lab copy of SensBee.

| # | Test | How | Today | With the fix |
| --- | --- | --- | --- | --- |
| 1 | Database crash, client retries | PostgreSQL killed for 5 s at 10 readings/s | Nothing confirmed lost, but a retry is **stored twice** | **200 of 200 exactly once** |
| 2 | Running-total race | 100 parallel +1 readings into an INCREMENTAL column | All got HTTP 200, but **total 17, not 100** | **100** |
| 3 | Connection pool starvation | 20 live dashboards open, then one reading | **Write fails after 30 s**; health check still OK | Open: needs a backend change |
| 4 | Migration test | 5 data bugs shown, migration applied, then undone | 5 bugs (totals, batch order, ring buffer ×2, duplicates) | **All 5 fixed**; undo works |
| 5 | Migration cost | Tables of 0.1, 1 and 5 million rows | — | **0.6 s lock per million rows** |
| 6 | Patroni failover | 3 nodes; kill primary, kill standby, kill etcd node, isolate primary | One database: writes stop | **0 of 2,201 lost**, never two primaries, **20 s pause** |
| 7 | Patroni, faster settings | Shorter failure detection | — | **Still 20 s** (Patroni minimum) |

## The fix: correct writes first

| Problem | Cause | Change |
| --- | --- | --- |
| Retry stored twice | Sensor tables have no key | `ingest_id` column with a unique index; PostgreSQL ignores a second copy |
| Wrong running totals and ring buffer | Parallel inserts read the same previous row | A lock per sensor and an insertion-order column, so inserts take turns |

The migration can be undone, and clients without an `ingest_id` behave as before.

## High availability

Setup: three PostgreSQL nodes with Patroni, etcd holding the leader lock, and HAProxy as the single address. A commit
waits for one standby, so a confirmed write survives losing the primary.

| Option | Failover | Data lost | Pros | Cons | Verdict |
| --- | --- | --- | --- | --- | --- |
| Today: one database | Manual | Up to 24 h | Nothing to run | Writes stop | Baseline |
| **Patroni + etcd + HAProxy** | **20 s (measured)** | **None (measured)** | Standard PostgreSQL; no two primaries | 7 more containers | **Recommended** |
| pg_auto_failover | 20–30 s | None | Fewer parts | Monitor is a single point of failure | Fallback |
| Manual promotion | Minutes | Seconds | Simplest | No automation; two-primary risk | Not enough |
| CloudNativePG | ~30 s | None | Backups built in | Needs Kubernetes | Only with Kubernetes |

Replication is not a backup: every option still needs WAL archiving to another host.

## Questions

1. Is a 20 s write pause with no data lost acceptable, or should we target Kubernetes?
2. May the migration go into the first merge request to SensBee?
3. May clients send an optional `ingest_id`, and must clients that retry send one?

Runs were on macOS; the RHEL VM rerun is next. Patroni was tested with a small test writer, not yet with the SensBee
backend: running the real backend on the Patroni cluster is the next step.
