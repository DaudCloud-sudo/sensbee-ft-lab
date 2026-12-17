"""F13: two SensBee backends on one database (verifies the synchronized cache).

  two-backends   Backend A (18080) and a second backend B (18081, same image, same database):
                 1. readings through both; 2. a login token from A used on B; 3. an API key used on B, revoked on A,
                 then used on B again (must be refused everywhere); 4. A killed, B keeps serving;
                 5. MQTT readings with both subscribers running (same client id).
"""
import json
import subprocess
import time
import uuid

from common import API, cli, connect, emit, encode, fixture, parser, reading

FILES = ["-f", "compose.yaml", "-f", "compose.multi.yaml"]


def compose(*args, files=FILES, timeout=120):
    p = subprocess.run(["docker", "compose", *files, *args], capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"docker compose {args[0]} exited {p.returncode}")
    return p.stdout


def wait_healthy(api, limit=60):
    start = time.monotonic()
    while time.monotonic() - start < limit:
        try:
            if api.call("/api/healthchecker", timeout=2)[0] == 200:
                return round(time.monotonic() - start, 1)
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError("backend did not become healthy")


def ingest(api, f, key, seq, label):
    status = None
    try:
        status = api.call(f.path + f"/data/ingest?key={key}", encode([reading(seq)]), timeout=5)[0]
    except OSError as exc:
        status = type(exc).__name__
    emit(kind="ingest", via=label, sequence=seq, status=status)
    return status


def run(a, f):
    b = API("http://127.0.0.1:18081")
    compose("up", "-d", "--no-build", "sb-sensbee-2")
    emit(kind="backend_b", healthy_after_s=wait_healthy(b))
    b.token = b.json("/auth/dev/login", method="POST")["jwt"]
    out = {}
    try:
        # 1. Both instances ingest into the same table.
        out["ingest_a"] = ingest(a, f, f.keys["WRITE"], 0, "A")
        out["ingest_b"] = ingest(b, f, f.keys["WRITE"], 1, "B")
        # 2. A login token is only known to the instance that issued it.
        b_token, b.token = b.token, a.token
        out["token_from_a_on_b"] = b.call("/auth/validate", authenticated=True, timeout=3)[0]
        b.token = b_token
        # 3. Revocation: B caches a key, A revokes it, B must refuse it.
        key = a.json(f.path + "/api_key/create", dict(name="lab-revoke", operation="WRITE"), authenticated=True)["id"]
        out["new_key_on_b_before_revoke"] = ingest(b, f, key, 2, "B")
        out["revoke_status_on_a"] = a.call(f.path + f"/api_key/{key}/delete", method="DELETE", timeout=5, authenticated=True)[0]
        time.sleep(3)  # generous: cache sync goes through PostgreSQL NOTIFY, normally milliseconds
        out["revoked_key_on_b"] = ingest(b, f, key, 3, "B")
        out["revoked_key_on_a"] = ingest(a, f, key, 4, "A")
        # 4. Instance A dies; B keeps serving.
        cid_a = compose("ps", "-q", "sb-sensbee").strip()
        subprocess.run(["docker", "kill", cid_a], capture_output=True, timeout=20)
        out["ingest_b_while_a_dead"] = ingest(b, f, f.keys["WRITE"], 5, "B")
        subprocess.run(["docker", "start", cid_a], capture_output=True, timeout=30)
        emit(kind="backend_a_restarted", healthy_after_s=wait_healthy(a))
        a.token = a.json("/auth/dev/login", method="POST")["jwt"]
        # 5. MQTT with two subscribers using the same client id.
        time.sleep(8)
        sensor_id = f.path.rsplit("/", 1)[1]
        for seq in (10, 11, 12):
            subprocess.run(["docker", "compose", "exec", "-T", "sb-service-mosquitto", "mosquitto_pub", "-q", "1",
                            "-t", f"/api/sensors/{sensor_id}/{f.keys['WRITE']}", "-m", json.dumps([reading(seq)])],
                           capture_output=True, timeout=20)
            time.sleep(1)
        time.sleep(5)
        broker_log = subprocess.run(["docker", "compose", "logs", "--no-color", "--since", "2m", "sb-service-mosquitto"],
                                    capture_output=True, text=True, timeout=20).stdout
        out["broker_client_takeovers"] = broker_log.count("already connected, closing old connection")
    finally:
        log_b = subprocess.run(["docker", "compose", *FILES, "logs", "--no-color", "sb-sensbee-2"],
                               capture_output=True, text=True, timeout=30).stdout
        emit(kind="backend_b_log", sync_lines=[l[-160:] for l in log_b.splitlines() if "sync" in l.lower()][-8:])
        compose("rm", "-sf", "sb-sensbee-2")
    rows = f.rows([0, 1, 2, 5, 10, 11, 12], max_rows=500)
    counts = {s: rows["sequences"].count(s) for s in (0, 1, 2, 3, 4, 5, 10, 11, 12)}
    out["mqtt_stored"] = sum(1 for s in (10, 11, 12) if counts[s])
    out["mqtt_duplicates"] = [s for s in (10, 11, 12) if counts[s] > 1]
    out["revoked_rows_stored"] = [s for s in (3, 4) if counts[s]]
    emit(kind="multi_result", **out, row_counts=counts)
    # Requirements: both serve (Q6); revocation applies everywhere; one instance dying does not stop ingest (Q5).
    return (out["ingest_a"] == 200 and out["ingest_b"] == 200 and out["revoked_key_on_b"] != 200
            and out["revoked_key_on_a"] != 200 and out["ingest_b_while_a_dead"] == 200
            and out["mqtt_stored"] == 3 and not out["mqtt_duplicates"])


def main():
    p = parser(__doc__.splitlines()[0])
    p.add_argument("case", choices=["two-backends"])

    def execute(args):
        api = connect(args, args.case, 12, 1)
        with fixture(api) as f:
            return run(api, f)

    raise SystemExit(cli(p, execute))


if __name__ == "__main__":
    main()
