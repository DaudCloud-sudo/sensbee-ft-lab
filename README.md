# sensbee-ft-lab

[![ci](https://github.com/DaudCloud-sudo/sensbee-ft-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/DaudCloud-sudo/sensbee-ft-lab/actions/workflows/ci.yml)

**Fault-tolerance lab for SensBee.** An isolated copy of SensBee (pinned in [`SENSBEE_PIN`](SENSBEE_PIN)) where we
break one part on purpose and count readings **lost**, **saved twice**, and whether the sender got a **clear answer**.
SensBee (MIT, DBIS@TU Ilmenau) is used unmodified; this repo only adds the test harness.
Public copy of a university group-study test repo: code, results and evidence.

## Quick start (Linux or macOS, Docker Compose v2)

```bash
git clone https://github.com/DaudCloud-sudo/sensbee-ft-lab.git && cd sensbee-ft-lab
SENSBEE_SRC=<path or URL of a SensBee checkout> scripts/setup.sh   # SensBee at the pin, creates .env
docker compose up -d --build --wait    # PostgreSQL, Rust backend (127.0.0.1:18080), Mosquitto, Node.js
bash ./run.sh known                    # control: one reading stored and read back (run first)
bash demo.sh F2                        # one test, readable result card
```

## The tests

One ID per test, defined once in [`tests/catalog.tsv`](tests/catalog.tsv). Details and today's results: [docs/tests.md](docs/tests.md).

| ID | What we break | `run.sh` case |
|---|---|---|
| F1 | Node.js killed during a reading | `transform-kill` |
| F2 | Node.js frozen; sender resends | `transform-hang` |
| F3 | Node.js stopped while 130 readings arrive | `transform-burst` |
| F4 | Script uses > 128 MB | `transform-memory` |
| F5 | Script loops forever, or is slow | `transform-endless`, `transform-slow` |
| F6 | Rust backend killed around the save | `transform-backend-kill` |
| F7 | PostgreSQL killed 5 s; senders resend | `db-kill --retry` |
| F8 | 100 parallel +1 into a running total | `db-incremental-race` |
| F9 | The only PostgreSQL goes down | `db-kill` |
| F10 | 20 live dashboards open | `db-pool-starvation` |
| F11 | MQTT readings while PostgreSQL is down | `db-mqtt-outage` |
| F12 | Mosquitto restarted | `mqtt-broker-restart` |
| F13 | Second backend on the same database | `two-backends` |
| PROOF | F1, F2, F3, F6 in a row, 40 readings | `exactly-once` |

```bash
bash ./run.sh F7            # by ID (or by case: bash ./run.sh db-kill --retry); raw JSON + evidence/
bash demo.sh F7             # same run, printed as a plain-English card
bash demo.sh all --pause    # F1..F13 with a summary table (~20 min)
bash demo.sh show all       # replay the last saved results; touches nothing
```

Every run writes `evidence/<case>-XXXXXXXX/` (command, build, exit code, JSON lines). `Exit 1` on today's SensBee
is usually the finding, not a harness error.

## Lab variants

| Command | Backend + worker |
|---|---|
| `scripts/proto.sh off` | Official SensBee (default) |
| `scripts/proto.sh on` | Stage 1 prototype: [`patches/minimal-fix.patch`](patches/minimal-fix.patch) (5 s limit, fail fast, `ingest_id`, Node.js memory fix) |
| `scripts/proto.sh cachesync` | Official + the existing `cache_sync` feature with a lab fix |

Run `bash ./run.sh known` after switching. Each evidence folder's `variant.txt` records which one ran.

## Layout

| Path | Contents |
|---|---|
| `run.sh`, `demo.sh` | Run a test (raw / readable) |
| `compose*.yaml` | Lab stack; `.multi` second backend, `.proto` / `.cachesync` variants |
| `tests/` | `catalog.tsv` (test IDs), `lab-tests/` (test code), load scripts |
| `scripts/` | `setup.sh`, `proto.sh`, `watchdog.sh` (restarts anything a test left stopped), `check_evidence.py` |
| `patches/` | Lab-only changes to SensBee for the prototype and `cache_sync` |
| `proposals/postgres-ft/` | Migration, Patroni failover trial (F9) |
| `evidence/` | Raw output of every committed run |
| `docs/` | [Tests](docs/tests.md), [results](docs/results/README.md), [contributing](docs/contributing.md) |

## Safety

`run.sh` refuses to run unless `source/` is the unmodified pin, Docker is local, the stack uses this folder's own
database volume and the API listens on loopback only. Tests that stop a container arm `scripts/watchdog.sh` first.
Nothing here talks to production.
