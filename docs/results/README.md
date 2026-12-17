# Results

Lab runs on official SensBee at `SENSBEE_PIN` (one backend, one Node.js worker) unless noted. Newest first.
Test IDs F1–F13 as in [../tests.md](../tests.md); write-ups from before 16 Dec use scenario numbers S1–S16.

| Date | Test | Outcome | Write-up · evidence |
| --- | --- | --- | --- |
| 2026-12-16 | F12 Mosquitto restart, F13 two backends | F12: after the restart SensBee never subscribes again, **0 of 10** saved, health 200. F13: login from A refused on B (401), revoked key still accepted on B (fixed with `cache_sync` lab build), MQTT **0 of 3** saved, 20 broker take-overs | [write-up](2026-12-16-broker-two-backends.md) · [F12](../../evidence/mqtt-broker-restart-zY7EOhRk), [F13](../../evidence/two-backends-R7ye4qhp) |
| 2026-12-15 | F7–F11 PostgreSQL (Docker Desktop, macOS) | F7: retry **duplicates** one reading (official) / 200 of 200 once (prototype). F8: total **17 instead of 100**. F9: Patroni **0 of 2,201 lost, 20 s pause**. F10: ingest fails after 30 s, health 200. F11: **20 of 20 MQTT readings lost** | [write-up](2026-12-15-postgres-ft.md), [summary](2026-12-15-postgres-ft-summary.md) · [F7](../../evidence/db-kill-retry-ckFK6eX5), [F9](../../evidence/db-patroni-failover-ZROeTcNA) |
| 2026-12-15 | PROOF, stage 1 prototype (`scripts/proto.sh on`) | Official **34 of 40 saved twice**, 10 s hangs; prototype **40 of 40 once**, max wait 5 s (3 runs). F2, F4 pass on the prototype | [write-up](2026-12-15-minimal-fix-prototype.md) · [official](../../evidence/exactly-once-mpUnxEPU), [prototype](../../evidence/exactly-once-dCRERfab) |
| 2026-12-15 | F4 memory | After one reading over 128 MB, **every later reading of that script fails** until Node.js restarts | [evidence](../../evidence/transform-memory-GbJvxA9a) |
| 2026-12-08 | F6 backend kill (25 kills) | Killed before the save: error, retry stored once. Kill between save and reply not hit (ms window). Each restart logs everyone out | [write-up](2026-12-08-burst-and-backend-kill.md) · [evidence](../../evidence/transform-backend-kill-hdJiV87f) |
| 2026-12-08 | F3 burst while Node.js down | All 130 stored later, but **0 of 130 senders got an answer**: every resend would duplicate | [write-up](2026-12-08-burst-and-backend-kill.md) · [evidence](../../evidence/transform-burst-nFdGYcai) |
| 2026-12-08 | F2 frozen worker | No answer for 15 s; resend; after unfreezing **both stored** | [write-up](2026-12-08-slow-script-and-frozen-worker.md) · [evidence](../../evidence/transform-hang-bOKMYMGv) |
| 2026-12-08 | F5 slow script | Same-script readings queue (0.9 → 4.5 s); another sensor answered in 11 ms | [write-up](2026-12-08-slow-script-and-frozen-worker.md) · [evidence](../../evidence/transform-slow-SPXOf7Vp) |
| 2026-12-03 | F1 worker killed mid-job | In-flight reading **lost**, no answer to the sender | [evidence](../../evidence/transform-kill-Xg9PxGu1) |
| 2026-12-03 | F5 endless script | HTTP 500 after ~1 s, Node.js survives, other sensors unaffected | [evidence](../../evidence/transform-endless-DSQB06Qi) |
| 2026-11-20 … 12-02 | Control, transform-check, transform-fault, HTTP load | Path works; readings sent while Node.js is down time out but are stored 4–8 s later | [known](../../evidence/known-itzIT4s0), [fault](../../evidence/transform-fault-4fRoqFgo), [load](../../evidence/load-300-3-5-kxDI7ECL) |
| 2026-12-17 | All F1–F13 again (official) | Same verdicts: 11 of 13 fail (F5, F6 pass). F8 total varies per run (17, 30) | `bash demo.sh show all` |
