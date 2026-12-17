# The 13 fault tests (F1–F13)

Every test breaks one part on purpose and counts: readings **lost**, readings **saved twice**, and whether the
sender got a **clear answer**. IDs are defined in [`tests/catalog.tsv`](../tests/catalog.tsv). Run one with
`bash demo.sh F<n>` (readable card) or `bash ./run.sh F<n>` (raw JSON).
Results below: official SensBee at `SENSBEE_PIN`, 3–17 Dec 2026.

| # | `run.sh` case | What we break | Today | Fixed by |
|---|---|---|---|---|
| F1 | `transform-kill` | Node.js killed while converting a reading | **Lost**, sender gets no answer | 5 s limit in Rust; retry on another worker |
| F2 | `transform-hang` | Node.js frozen (`docker pause`); sender resends | No answer, then **saved twice** | 5 s limit + receipt number (`ingest_id`) |
| F3 | `transform-burst` | Node.js stopped while 130 readings arrive | 0 of 130 answered, all stored later: every resend doubles | Inbox: 202 "accepted", stored once |
| F4 | `transform-memory` | Script uses > 128 MB | That sensor's script stays broken until restart | Rebuild the sandbox (Node.js fix) |
| F5 | `transform-endless`, `transform-slow` | Endless or slow script | Stopped after 1 s; other sensors unaffected | Passes today |
| F6 | `transform-backend-kill` | Rust killed at 15 moments around the save | Clear error, resend stored once | Passes today |
| F7 | `db-kill --retry` | PostgreSQL killed 5 s; senders resend | One reading **saved twice** | Receipt number |
| F8 | `db-incremental-race` | 100 parallel "+1" into a running total | All "OK", total **17–30 instead of 100** | Migration: per-sensor lock |
| F9 | `db-kill` (+ Patroni trial) | The only PostgreSQL goes down | Writes stop until it is restarted | 3 PostgreSQL + Patroni: 0 of 2,201 lost, 20 s pause |
| F10 | `db-pool-starvation` | 20 live dashboards open | New readings fail after 30 s; health "OK" | Separate pool; real health check |
| F11 | `db-mqtt-outage` | MQTT readings while PostgreSQL is down | **20 of 20 lost silently** | QoS 1, "got it" only after the inbox |
| F12 | `mqtt-broker-restart` | Mosquitto restarted | Never subscribes again: 0 of 10 saved | Resubscribe on reconnect; persistent session |
| F13 | `two-backends` | Second backend on the same database | Login works on one only; MQTT 0 saved; revoked key works (fixed by `cache_sync`) | Shared cache + logins in DB + `$share` subscription |
| Proof | `exactly-once` | F1, F2, F3, F6 in a row, 40 readings | **34 of 40 saved twice** | Stage 1 prototype: **40 of 40 once** |

11 of 13 fail today. "Done" for the redesign = every row passes.

## Reading the output
`bash demo.sh F2` prints a card: what the test does, what a fault-tolerant system must do, `ok`/`BAD` lines and a
verdict. Raw JSON (`run.sh`): look at the line whose kind ends in `_outcome` or `_result`, then `test_summary`:

```bash
grep -E '_(outcome|result)"|test_summary' evidence/<folder>/result.jsonl
```

Key fields: `missing` (lost, must be `[]`), `duplicates` (saved twice, must be `[]`), `status` (`200` ok,
`null`/`TimeoutError` = no answer). `Exit 1` on today's SensBee is the finding, not a harness error.

## Other cases
`known` (control: one reading stored and read back, run first), `transform-check`, `transform-fault`,
`old-sizes`, `boundary`, `concurrency`, `lock`, `lock-timeout`, `commit`, `load RATE SENSORS READINGS`, `rate`.

Write-ups in [results/](results/README.md) from before 16 Dec label the first analysis doc's scenarios S1–S16;
F1–F13 always means the tests above (same numbering in the slides, `run.sh` and `demo.sh`).
