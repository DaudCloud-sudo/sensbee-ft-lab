# Mosquitto restart and two backends (16 Dec)

Both tests were requested in the project review: "solutions for Mosquitto broker failure, not only the SensBee
connection" and "verify the synchronized cache works in the distributed SensBee deployment".

## `mqtt-broker-restart`: Mosquitto stopped for 10 s (official, `evidence/mqtt-broker-restart-zY7EOhRk`)

Each reading is a separate QoS 1 publish from its own client container, like a device.

| Phase | Sent | Broker accepted | Stored |
|---|---|---|---|
| Before the outage | 5 | 5 | 5 |
| During (broker stopped) | 5 | 0 (connection refused) | 0 |
| 10 s after restart | 5 | 5 | **0** |
| 40 s after restart | 5 | 5 | **0** |

- SensBee's MQTT client reconnects by itself (retries after 1, 2, 4, 8 s; "connected to broker" 31 s after the stop),
  but the broker log shows no SUBSCRIBE from `sensbee-sub` afterwards: it connects with a clean session and never
  subscribes again. **Every MQTT reading after a broker restart is lost** until the backend restarts.
- The health check answers 200 throughout.
- During the outage devices cannot connect at all, so a device that buffers can resend; one that does not loses the reading.

Fix (backend): subscribe again on every ConnAck, or a persistent session (`clean_session=false`, fixed client id),
plus QoS 1 so the broker keeps messages for SensBee while it is away. Broker failure itself: options a–d in the brief.

## `two-backends`: a second backend on the same database

Backend B = same image, same database, API on 127.0.0.1:18081 (`compose.multi.yaml`), removed after the test.

| Check | Official (`two-backends-qt5RktDH`) | With cache_sync + lab fix (`two-backends-R7ye4qhp`) |
|---|---|---|
| Reading through A, through B | 200, 200 | 200, 200 |
| Login token from A used on B | **401** | **401** |
| API key revoked on A (204), then used on B after 3 s | **200, row stored** | 401, nothing stored |
| A killed, reading through B | 200 | 200 |
| MQTT with both backends running (3 readings) | **0 of 3 stored**; 20 "client already connected" takeovers | same |

Findings:
1. **The synchronized cache is off in the official build** (cargo feature `cache_sync`). Without it, a revoked API
   key keeps working on every other instance until that instance restarts.
2. **At the pin it does not work when switched on:** two compile errors in `state.rs`; after those, the server
   never accepts a connection, because the relay worker loops on a blocking `std::sync::mpsc` receiver inside
   `tokio::spawn` and `#[actix_web::main]` is single-threaded. `patches/cache-sync-lab-fix.py` (lab only, about
   10 lines) fixes both; with it, revocation reaches the other instance. It covers sensors, API keys, users, roles
   and groups (handlers exist for each); not tested beyond API keys.
3. **Login tokens are per instance** (in-memory token cache): a token from A is refused by B.
4. **Two backends must not both subscribe to MQTT today:** both use the fixed client id `sensbee-sub`, so the
   broker keeps disconnecting one for the other, and with the missing resubscribe nothing is stored. Needs a
   unique client id per instance plus an MQTT 5 shared subscription (`$share/sensbee/...`), so each message goes to one instance.
5. One backend dying does not stop HTTP ingest through the other: the load balancer is what makes this useful.

Run them: `bash ./run.sh mqtt-broker-restart`; `bash ./run.sh two-backends` (official), then
`scripts/proto.sh cachesync && bash ./run.sh known && bash ./run.sh two-backends`, and `scripts/proto.sh off` afterwards.
