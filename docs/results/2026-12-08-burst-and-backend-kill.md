# S13 burst during an outage, S8/S9 backend crash — 8 December 2026

> Scenario numbers S1–S16 refer to the first analysis doc; the 13 tests are F1–F13 ([docs/tests.md](../tests.md)).

Lab only: SensBee `eb132d6b`, one backend and one Node worker. A control `known` run passed before each fault run.

## S13 — 130 readings while Node is down

`bash ./run.sh transform-burst` · exit 1 (FAIL, the finding) · [transform-burst-nFdGYcai](../../evidence/transform-burst-nFdGYcai)

| Step | Result |
| --- | --- |
| Node stopped, 130 transformed readings sent at once | **0 of 130 clients got an answer** (all timed out at 8 s) |
| During the outage | API health 200 (3 ms); plain ingest to a sensor without a transformer 200 (19 ms) |
| Node started again | first new reading HTTP 200, 1.4 s after the start |
| Rows after 6 s settle | **all 130 stored**, none missing, no duplicates |

**Meaning.** The code hypothesis was "the 100-slot channel fills, then requests block". They do block, but
inside the open HTTP request: nothing is dropped, and once Node is back the backlog drains in a few
seconds. No data is lost (Q1 holds). But every one of the 130 clients was told nothing and their readings were stored
anyway. A client that retries after a timeout would create up to 130 duplicates. This is the S7 effect at scale
(Q2, Q4). Rust keeps no deadline and does not answer "unavailable" while Node is down.

## S8/S9 — backend killed while it handles a transformed reading

`bash ./run.sh transform-backend-kill` · exit 0 (PASS) · [transform-backend-kill-hdJiV87f](../../evidence/transform-backend-kill-hdJiV87f)
(first calibration run: [transform-backend-kill-1rKTmn3J](../../evidence/transform-backend-kill-1rKTmn3J), see "Side finding")

The script takes 900 ms, so the insert commits at about 0.91 s. `docker kill --signal SIGKILL` on `sb-sensbee`
was sent at 0.30 s, densely between 0.852 and 0.876 s, and at 1.5 s. After each kill, the backend was restarted
(healthy in about 1.4 s), and any reading without HTTP 200 was retried, as a normal client would.

| Outcome (25 kills over both runs) | Count | Meaning |
| --- | --- | --- |
| Connection error, nothing stored, retry stored it once (S8) | 7 | Safe: the transaction never committed |
| HTTP 200 before the kill landed | 18 | Normal |
| Error but row already committed (S9) | **0** | Not reproduced |

Final rows: every reading exactly once, no duplicates, none missing.

**Meaning.** S8 is safe today: a crash before the commit loses nothing as long as the client retries. S9 was not
hit: the commit-to-reply window is a few milliseconds, and an outside kill lands with about ±30 ms jitter. S9
stays a code-level risk. Showing it would need a delay injected between the insert and the reply, which
means changing SensBee, so it is out of scope for this lab. The client-side effect of S9, "stored but the client
saw a failure", is already measured at scale by S7 and S13.

## Side finding — a restart logs everybody out

After each backend restart, the token from `/auth/dev/login` issued before it got **401** on `/auth/validate`
(15 of 15 restarts). Valid tokens are kept only in process memory (`authentication/token_cache.rs`, a static
`HashMap`). Consequences for the redesign (Q5, Q6):

- every backend restart or crash invalidates all sessions;
- with several backend instances, a token works only on the instance that issued it, unless a load balancer
  keeps users on one instance or this cache is shared or synced.

This belongs with the multi-instance and cache-sync work. The first calibration run ended with a harness
error for this reason; the harness now logs in again after every restart.

## What a redesign needs

| Need | Shown by |
| --- | --- |
| A deadline on the Rust wait, and a fast "unavailable" answer while no worker is connected | S7, S13 |
| An ingestion id checked at the database, so a retried reading is inserted once | S7, S13 (client effect of S9) |
| Clients retry on connection errors and 5xx | S8 (safe only with a retry) |
| Login tokens valid across restarts and instances | side finding |
