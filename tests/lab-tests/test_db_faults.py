"""Database fault tests for SensBee (postgres-ft track). Lab only; each run uses a fresh sensor.

  db-kill [--retry]      F9 / F7 (--retry): PostgreSQL SIGKILLed for 5 s under steady HTTP ingest. Without --retry every reading is
                         sent once; with --retry the client resends a failed reading with the same ingest_id for 30 s.
  db-mqtt-outage         MQTT readings before, during and after a 10 s PostgreSQL outage (F11).
  db-pool-starvation     Live-event WebSockets each hold a pooled DB connection; does ingest still work? (F10)
  db-incremental-race    100 concurrent +1 readings into an INCREMENTAL column; the last total must be 100 (F8).
                         --prepared first adds row_seq/ingest_id to the fresh table and regenerates its trigger, which
                         is what a backend with migration 20261215120000_fault_tolerance would do for a new sensor.

PASS means the behaviour the redesign aims for: nothing acknowledged is lost, nothing is stored twice, and every
reading ends either stored exactly once or with an honest error. On official SensBee a FAIL is usually the finding.
"""
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import socket
import subprocess
import threading
import time
import uuid

from common import COLUMNS, cli, connect, emit, encode, fixture, parser, reading, sql

DB = "sb-postgres"


def compose(*args, timeout=60):
    p = subprocess.run(["docker", "compose", *args], capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"docker compose {args[0]} exited {p.returncode}")
    return p.stdout


def container_state(service):
    cid = compose("ps", "-aq", service).strip()
    status, restarts, started = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Status}} {{.RestartCount}} {{.State.StartedAt}}", cid],
        capture_output=True, text=True, check=True).stdout.split()
    return dict(service=service, status=status, restarts=int(restarts), started_at=started)


def wait_db_healthy(limit=60):
    start = time.monotonic()
    while time.monotonic() - start < limit:
        cid = compose("ps", "-q", DB).strip()
        if cid and subprocess.run(["docker", "inspect", "--format", "{{.State.Health.Status}}", cid],
                                  capture_output=True, text=True).stdout.strip() == "healthy":
            return round(time.monotonic() - start, 2)
        time.sleep(0.5)
    raise RuntimeError("PostgreSQL did not become healthy again")


def stored_counts(f, expected, max_rows=2000):
    got = f.rows(expected, max_rows=max_rows)
    counts = {}
    for seq in got["sequences"]:
        counts[seq] = counts.get(seq, 0) + 1
    return got, counts


# ------------------------------------------------------------------------------------------------ db-kill (F7, F9)
def db_kill(api, f, retry):
    rate, total, kill_at, down_for = 10, 200, 5.0, 5.0
    results = {}
    t0 = time.monotonic()
    marks = {}

    def one(seq):
        time.sleep(max(0, t0 + seq / rate - time.monotonic()))
        ingest_id = str(uuid.uuid4())
        attempts = []
        deadline = time.monotonic() + 30
        while True:
            sent = round(time.monotonic() - t0, 3)
            r = f.send(encode([reading(seq)]), timeout=3, **({"ingest_id": ingest_id} if retry else {}))
            attempts.append(dict(at=sent, status=r["status"], ms=r["request_ms"], transport=r.get("transport")))
            if r["status"] == 200 or not retry or time.monotonic() > deadline:
                break
            time.sleep(1)
        results[seq] = attempts

    def faults():
        time.sleep(max(0, t0 + kill_at - time.monotonic()))
        compose("kill", DB)
        marks["killed"] = round(time.monotonic() - t0, 3)
        emit(kind="fault", action="kill", service=DB, at_s=marks["killed"])
        time.sleep(down_for)
        compose("start", DB)
        marks["started"] = round(time.monotonic() - t0, 3)
        emit(kind="fault", action="start", service=DB, at_s=marks["started"])
        marks["healthy_after_s"] = wait_db_healthy()

    with ThreadPoolExecutor(max_workers=40) as pool:
        fault = pool.submit(faults)
        list(pool.map(one, range(total)))
        fault.result()
    time.sleep(3)
    got, counts = stored_counts(f, range(total))
    acked_lost, failed_stored, lost, dup = [], [], [], []
    for seq, attempts in results.items():
        ok = attempts[-1]["status"] == 200
        n = counts.get(seq, 0)
        if ok and n == 0:
            acked_lost.append(seq)
        if not ok and n > 0:
            failed_stored.append(seq)
        if not ok and n == 0:
            lost.append(seq)
        if n > 1:
            dup.append(seq)
    statuses = {}
    for attempts in results.values():
        for a in attempts:
            key = str(a["status"] or a["transport"])
            statuses[key] = statuses.get(key, 0) + 1
    after_start = sorted(a["at"] for at in results.values() for a in at
                         if a["status"] == 200 and a["at"] >= marks["started"])
    last_fail = max((a["at"] for at in results.values() for a in at if a["status"] != 200), default=None)
    worst_ms = max(a["ms"] for at in results.values() for a in at)
    backend = container_state("sb-sensbee")
    emit(kind="db_kill_result", retry=retry, readings=total, attempt_statuses=statuses,
         killed_at_s=marks["killed"], started_at_s=marks["started"], db_healthy_after_start_s=marks["healthy_after_s"],
         first_200_after_start_s=round(after_start[0] - marks["started"], 2) if after_start else None,
         last_failed_attempt_at_s=last_fail, longest_request_ms=worst_ms,
         stored_rows=got["stored"], acked_but_lost=acked_lost, failed_but_stored=failed_stored,
         never_stored=lost, duplicates=dup, retried_readings=sum(len(a) > 1 for a in results.values()),
         backend=backend)
    health = api.json("/api/healthchecker")["status"]
    emit(kind="after", api_health=health)
    if retry:
        passed = not acked_lost and not dup and not lost and got["stored"] == total
    else:
        passed = not acked_lost and not dup and not failed_stored
    return passed and health == "success"


# --------------------------------------------------------------------------------------------- db-mqtt-outage
def mqtt_publish(f, sequences, rate=5):
    sensor_id = f.path.rsplit("/", 1)[1]
    cmd = ["docker", "compose", "exec", "-T", "sb-service-mosquitto", "mosquitto_pub", "-V", "mqttv311",
           "-h", "127.0.0.1", "-p", "1883", "-q", "1", "-l", "-t", f"/api/sensors/{sensor_id}/{f.keys['WRITE']}"]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, text=True, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as client:
        start = time.monotonic()
        for i, seq in enumerate(sequences):
            time.sleep(max(0, start + i / rate - time.monotonic()))
            client.stdin.write(json.dumps([reading(seq)]) + "\n")
            client.stdin.flush()
        client.stdin.close()
        if client.wait(timeout=10):
            raise RuntimeError("MQTT publisher failed")


def db_mqtt_outage(api, f):
    phases = dict(before=list(range(0, 5)), during=list(range(100, 120)), after=list(range(200, 205)))
    mqtt_publish(f, phases["before"])
    time.sleep(2)
    compose("kill", DB)
    emit(kind="fault", action="kill", service=DB)
    t_down = time.monotonic()
    mqtt_publish(f, phases["during"])
    time.sleep(max(0, 10 - (time.monotonic() - t_down)))
    compose("start", DB)
    emit(kind="fault", action="start", service=DB, down_s=round(time.monotonic() - t_down, 2),
         healthy_after_s=wait_db_healthy())
    time.sleep(5)
    mqtt_publish(f, phases["after"])
    time.sleep(5)
    expected = [s for p in phases.values() for s in p]
    got, counts = stored_counts(f, expected)
    summary = {name: dict(sent=len(seqs), stored=sum(1 for s in seqs if counts.get(s)),
                          duplicates=[s for s in seqs if counts.get(s, 0) > 1])
               for name, seqs in phases.items()}
    backend = container_state("sb-sensbee")
    emit(kind="db_mqtt_result", phases=summary, backend=backend)
    return all(p["stored"] == p["sent"] and not p["duplicates"] for p in summary.values())


# ----------------------------------------------------------------------------------------- db-pool-starvation
class LiveSocket:
    """Minimal WebSocket client: opens /api/les/v1/stream/ws and answers pings so the server keeps the socket."""

    def __init__(self, host, port, token):
        self.sock = socket.create_connection((host, port), timeout=5)
        key = b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /api/les/v1/stream/ws HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                           f"Authorization: {token}\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise RuntimeError("live-events handshake closed")
            head += chunk
        self.status = int(head.split(b" ", 2)[1])
        self.closed_by_server = None
        self.alive = True
        self.sock.settimeout(None)
        threading.Thread(target=self._read, daemon=True).start()

    def _frame(self, opcode, payload=b""):
        mask = os.urandom(4)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes([0x80 | opcode, 0x80 | len(payload)]) + mask + body)

    def _recv(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError
            data += chunk
        return data

    def _read(self):
        try:
            while True:
                b1, b2 = self._recv(2)
                n = b2 & 0x7F
                if n == 126:
                    n = int.from_bytes(self._recv(2), "big")
                elif n == 127:
                    n = int.from_bytes(self._recv(8), "big")
                payload = self._recv(n)
                opcode = b1 & 0x0F
                if opcode == 0x9:
                    self._frame(0xA, payload[:125])
                elif opcode == 0x8:
                    self.closed_by_server = payload[2:].decode(errors="replace")
                    break
        except (ConnectionError, OSError):
            pass
        self.alive = False

    def close(self):
        try:
            self._frame(0x8, (1000).to_bytes(2, "big"))
        except OSError:
            pass
        self.sock.close()


def db_pool_starvation(api, f):
    sockets, steps, seq = [], [], 0
    passed = True
    try:
        for target in (0, 10, 18, 20, 25):
            while len(sockets) < target:
                s = LiveSocket(api.host.hostname, api.host.port, api.token)
                if s.status != 101:
                    raise RuntimeError(f"live-events handshake HTTP {s.status}")
                sockets.append(s)
            time.sleep(3)
            open_now = sum(s.alive for s in sockets)
            pg_conns = sql("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                           "AND backend_type = 'client backend'").strip()
            r = f.send(encode([reading(seq)]), timeout=40)
            health = api.call("/api/healthchecker", timeout=40)
            step = dict(websockets_requested=target, websockets_open=open_now, db_client_connections=int(pg_conns) - 1,
                        ingest_status=r["status"], ingest_ms=r["request_ms"], ingest_transport=r.get("transport"),
                        health_status=health[0], health_ms=health[2],
                        server_closed=sorted({s.closed_by_server for s in sockets if s.closed_by_server}))
            emit(kind="pool_step", **step)
            steps.append(step)
            seq += 1
            if r["status"] != 200 or r["request_ms"] > 2000:
                passed = False
                break
    finally:
        for s in sockets:
            s.close()
    time.sleep(2)
    r = f.send(encode([reading(999)]), timeout=40)
    emit(kind="after_close", ingest_status=r["status"], ingest_ms=r["request_ms"])
    return passed and r["status"] == 200


# ---------------------------------------------------------------------------------------- db-incremental-race
@contextmanager
def incremental_fixture(api):
    columns = [COLUMNS[0], dict(name="cnt", val_type="INT", val_unit="count", val_ingest="INCREMENTAL")]
    name = f"{api.prefix}-{uuid.uuid4().hex[:12]}"
    sensor_id = str(uuid.UUID(api.json("/api/sensors/create", dict(
        name=name, permissions=[], columns=columns, storage=dict(variant="DEFAULT", params={})),
        authenticated=True)["uuid"]))
    path = f"/api/sensors/{sensor_id}"
    table = "s_" + sensor_id.replace("-", "")
    emit(kind="fixture", name=name, sensor_id=sensor_id, derived_table=table, columns=["sequence", "cnt INCREMENTAL"])
    key = api.json(path + "/api_key/create", dict(name="lab-WRITE", operation="WRITE"), authenticated=True)["id"]
    try:
        yield path, table, key
    finally:
        api.json(path + f"/api_key/{key}/delete", authenticated=True, method="DELETE")
        emit(kind="cleanup", sensor_id=sensor_id, retained_sensor=True)


def db_incremental_race(api, prepared):
    total, workers = 100, 20
    with incremental_fixture(api) as (path, table, key):
        if prepared:
            if sql("SELECT to_regproc('ft_prepare_data_table') IS NOT NULL").strip() != "t":
                raise RuntimeError("migration 20261215120000_fault_tolerance is not applied to the lab database")
            sql(f"SELECT ft_prepare_data_table('{table}'); SELECT create_sensor_column_ingest_incremental('{table}', 'cnt');")
        trigger = sql(f"SELECT p.prosrc FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid "
                      f"WHERE t.tgrelid = '{table}'::regclass AND NOT t.tgisinternal AND t.tgname LIKE '%ingest'")
        emit(kind="trigger", locked="ft_lock_sensor" in trigger, orders_by_row_seq="row_seq desc" in trigger)
        start = time.monotonic()

        def one(seq):
            q = f"{path}/data/ingest?key={key}"
            return api.call(q, encode([dict(sequence=seq, cnt=1)]), timeout=10)[0]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = list(pool.map(one, range(total)))
        elapsed = round(time.monotonic() - start, 2)
        rows, last_total, distinct = sql(f'SELECT count(*), (SELECT cnt FROM "{table}" ORDER BY '
                                         f'{"row_seq" if prepared else "created_at"} DESC LIMIT 1), '
                                         f'count(DISTINCT cnt) FROM "{table}"').strip().split("|")
        emit(kind="incremental_result", prepared=prepared, posts=total, concurrent_clients=workers,
             http_200=statuses.count(200), seconds=elapsed, rows=int(rows), latest_total=int(last_total),
             distinct_totals=int(distinct), expected_total=total)
        return statuses.count(200) == total and int(last_total) == total and int(distinct) == total


def main():
    p = parser(__doc__.splitlines()[0])
    p.add_argument("case", choices=["db-kill", "db-mqtt-outage", "db-pool-starvation", "db-incremental-race"])
    p.add_argument("--retry", action="store_true")
    p.add_argument("--prepared", action="store_true")

    def execute(args):
        posts = dict(db_kill=600, db_mqtt_outage=0, db_pool_starvation=6, db_incremental_race=100)[args.case.replace("-", "_")]
        api = connect(args, args.case, posts, 40)
        if args.case == "db-incremental-race":
            return db_incremental_race(api, args.prepared)
        with fixture(api) as f:
            f.verified_table()
            if args.case == "db-kill":
                return db_kill(api, f, args.retry)
            if args.case == "db-mqtt-outage":
                return db_mqtt_outage(api, f)
            return db_pool_starvation(api, f)

    raise SystemExit(cli(p, execute))


if __name__ == "__main__":
    main()
