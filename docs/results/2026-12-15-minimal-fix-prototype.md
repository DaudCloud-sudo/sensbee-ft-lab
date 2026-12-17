# Minimal fix prototype: exactly-once ingest under failures — 15 December 2026

> Scenario numbers S1–S16 refer to the first analysis doc; the 13 tests are F1–F13 ([docs/tests.md](../tests.md)).

Lab only. Official SensBee `eb132d6b` versus the same commit plus [`patches/minimal-fix.patch`](../../patches/minimal-fix.patch)
(70 lines added, 13 removed, in 12 files), built by `scripts/proto.sh on`. Nothing in the official project was changed.

## Result

| Acceptance test `exactly-once` (40 readings, retrying client) | Official | Prototype |
| --- | --- | --- |
| Readings stored exactly once | **6 of 40** | **40 of 40** (3 runs in a row) |
| Readings stored twice | **34** | 0 |
| Readings lost | 0 | 0 |
| Longest single wait for an answer | 10.0 s (client timeout; no server answer) | 5.0 s (server deadline) |
| Verdict | FAIL ([eRKs1M5Y](../../evidence/exactly-once-eRKs1M5Y), [dCRERfab](../../evidence/exactly-once-dCRERfab)) | PASS ([mpUnxEPU](../../evidence/exactly-once-mpUnxEPU), [x9fVb2Re](../../evidence/exactly-once-x9fVb2Re), [kazmFOl2](../../evidence/exactly-once-kazmFOl2)) |

| Single-fault tests | Official | Prototype |
| --- | --- | --- |
| Worker killed mid-job (`transform-kill`, S5) | no answer, reading lost | immediate HTTP 500, nothing stored, so a retry is safe ([GVVjU6q5](../../evidence/transform-kill-GVVjU6q5)) |
| Worker frozen (`transform-hang`, S7) | no answer, retry stored twice | HTTP 500 after 5.0 s, nothing stored ([7EcY0Lrp](../../evidence/transform-hang-7EcY0Lrp)) |
| Script over 128 MB (`transform-memory`, S4) | **every later reading for that script fails** until Node restarts ([GbJvxA9a](../../evidence/transform-memory-GbJvxA9a)) | refused once, then the script works again ([yAmaVYPp](../../evidence/transform-memory-yAmaVYPp)) |
| Normal transformation (`transform-check`) | PASS | PASS ([R3Vu4Lod](../../evidence/transform-check-R3Vu4Lod)) |

## How the acceptance test works

`bash ./run.sh exactly-once` plays a well-behaved sensor. Every reading has its own `ingest_id`. On a timeout or
error the client waits 1 s and sends the same reading again, for up to 30 s. Four faults run one after another:

| Phase | Fault | Readings |
| --- | --- | --- |
| A | Node worker gets SIGKILL 0.3 s into an 800 ms job, restarted 2 s later | 1 |
| B | Node worker frozen (`docker compose pause`) for 12 s | 4 |
| C | Node worker stopped; 30 readings sent at once; worker started 10 s later | 30 |
| D | Rust backend gets SIGKILL at 0.3, 0.86, 0.87, 0.88 and 1.5 s into a 900 ms job, then restarted | 5 |

PASS requires every reading to be stored exactly once, every client to end with HTTP 200, and no single request to
wait longer than 7 s.

## What the patch changes

| # | Change | Where | Fixes |
| --- | --- | --- | --- |
| 1 | Deadline of 5 s on the wait for Node (`tokio::time::timeout`) | `sensor_data_transform.rs` | S7, S13: silent hangs |
| 2 | Fail fast with an error when no worker is connected | same | S6, S13: requests queued blind |
| 3 | Answer all jobs in flight with an error when the connection drops | same | S5: lost in-flight job |
| 4 | Reconnect instead of ending the bridge task when a send fails; reconnect backoff capped at 2 s (was 30 s) | same | S11/S12 class; recovery time |
| 5 | Optional `ingest_id` query parameter. Rows get `ingest_id:<row index>` in a new nullable column with a unique index per sensor; the insert uses `ON CONFLICT DO NOTHING` | `requests.rs`, `http.rs`, `ingest.rs`, `data_db.rs`, `sensor_entity_db.rs` | S7, S13, S9: duplicates on retry |
| 6 | Drop a disposed isolate from Node's script cache | `services/node.js/app.js` | S4: script broken until restart |

Why `ingest_id` and not the timestamp: rows stamped by the server share `CURRENT_TIMESTAMP` within one transaction,
so a unique timestamp would drop rows of a batch. Requests without `ingest_id` behave exactly as before, because NULL
ids never conflict.

## Runs that did not pass, and why

- [Q6QiMDaf](../../evidence/exactly-once-Q6QiMDaf) (patch v1, without the backoff cap): phase C failed. Requests correctly
  got "unavailable" in 42 ms, but Rust's 8 s reconnect backoff kept the service down after Node was back, and the test
  client gave up after 12 attempts. This led to change 4's backoff cap and the 30 s client. The official run
  [eRKs1M5Y](../../evidence/exactly-once-eRKs1M5Y) used the same 12-attempt client: 34 duplicates, the same as with the 30 s client.
- [s3ONSn21](../../evidence/exactly-once-s3ONSn21) (harness error): a 300 s watchdog left over from an earlier run fired
  during phase B and restarted the worker. Fixed: arming a watchdog now cancels older ones, and `run.sh` disarms its
  watchdog when a test ends.
- [Zw3ARPjT](../../evidence/transform-memory-Zw3ARPjT): S4 on patch v2, before change 6 (Node was still the official build).

Patch versions: v1 `3952a79c6b16` (changes 1–3, 5) · v2 `531d06049b04` (+ backoff cap) · v3 `d83f1c8f5b47` (+ change 6).
From now on, `variant.txt` records the backend and worker revisions.

## Open points before this becomes a merge request to SensBee

- Migration: existing sensor tables need the `ingest_id` column and unique index (the prototype only covers new sensors).
- MQTT: `ingest_id` is `None` for MQTT today. The MQTT message (or a payload field) needs an id for QoS 1 redelivery.
- The 5 s deadline and the 2 s backoff cap are first guesses; they should come from measurement.
- Wasted work: after a deadline, Node may still run the job; its late reply is dropped.
- Still one Node worker: the patch makes failures honest and safe to retry, but not highly available. That is stage 2.
