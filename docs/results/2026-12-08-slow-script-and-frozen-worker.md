# S3 slow script and S7 hung worker — 8 December 2026

> Scenario numbers S1–S16 refer to the first analysis doc; the 13 tests are F1–F13 ([docs/tests.md](../tests.md)).

Lab only: SensBee `eb132d6b`, one backend and one Node worker on one RHEL 10 VM. Control `known` passed first
([known-P2QUXT6H](../../evidence/known-P2QUXT6H)).

## S3 — slow script (900 ms, under the 1 s limit)

`bash ./run.sh transform-slow` · exit 0 (PASS) · [transform-slow-SPXOf7Vp](../../evidence/transform-slow-SPXOf7Vp)

Sensor A's script busy-waits 900 ms. Five readings for A were sent at the same moment. Sensor B, with its own
fast script, sent one reading 0.2 s into the burst.

| What | Result |
| --- | --- |
| A, five readings at once | all HTTP 200 after 0.92, 1.82, 2.72, 3.62, 4.52 s: **one after another** |
| B, during A's burst | HTTP 200 in **11 ms**: not blocked |
| Rows | A 0–6 and B 0–1 exact, no duplicates |

**Meaning.** Node runs one isolate per script, and an isolate runs one job at a time. A slow script queues
**its own sensor's** readings, but other scripts carry on. The 1 s limit is per run, not per wait: the 5th reading
waited 4.5 s and still succeeded. Under a steady rate above about 1 reading/s, the queue for that sensor
grows without bound and its clients start timing out, which then leads to the S7 duplicate below. Q3 holds for
other sensors; the per-script queue needs a bound or a deadline in any redesign.

## S7 — worker alive but not answering (`docker compose pause`)

`bash ./run.sh transform-hang` · exit 1 (FAIL, the finding) · [transform-hang-bOKMYMGv](../../evidence/transform-hang-bOKMYMGv)

| Step | Result |
| --- | --- |
| Worker paused | process frozen, container still "running/paused", no restart |
| API health during the hang | HTTP 200 in 2 ms: Rust is fine, only the transform path hangs |
| Reading 2 | **no answer**; client gave up after 15 s (Rust has no deadline) |
| Client retries reading 2 | no answer again; gave up after 5 s |
| Worker unpaused | both queued jobs for reading 2 ran at once (Node log) |
| Reading 3 after unpause | HTTP 200 in 8 ms |
| Final rows | sequences `0, 1, 2, 2, 3`: **reading 2 stored twice** |

**Meaning.** This is the first *measured* duplicate. The client was told nothing and did what any client does: it
retried. Rust had kept both requests waiting with no deadline, and both were stored once the worker woke up. That
breaks Q2 (single insert) and Q4 (clear answer). Nothing detects a hung worker: the WebSocket stays open, so
Rust does not reconnect.

**What a redesign needs (every option A–F):** a deadline on the Rust wait, so a hung worker gives a clear error;
a health signal that notices "connected but not answering"; and an ingestion id checked at the database, so a
retried reading is not inserted twice. The deadline alone is not enough: the late job would still be stored after
the client was told "failed".
