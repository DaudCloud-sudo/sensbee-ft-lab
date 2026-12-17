"""Exercise one local ingestion path, then run its bounded follow-up."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import runpy
import subprocess
import time
from urllib.error import HTTPError
from urllib.parse import urlencode

load = runpy.run_path(str(Path(__file__).with_name("load-ramp.py")))
request = load["request"]
reading = load["reading"]
percentile_ms = load["percentile_ms"]
GUEST = "51fd9bb7-3214-4089-adb9-474eb82b447a"
APP = Path(__file__).resolve().parents[1]


def check_guard():
    marker = os.environ.get("SENSBEE_LOAD_STOP")
    if marker and Path(marker).is_file():
        raise RuntimeError("Guest guard stopped dispatch")


def mqtt_send(sensor, first, count, rate):
    # The broker logs topics. The synthetic sensor uses a keyless topic.
    cmd = ["docker", "compose", "--profile", "full", "exec", "-T",
           "sb-service-mosquitto", "mosquitto_pub", "-V", "mqttv311",
           "-h", "127.0.0.1", "-p", "1883", "-q", "1", "-l",
           "-t", f"/api/sensors/{sensor}"]
    with subprocess.Popen(cmd, cwd=APP, stdin=subprocess.PIPE, text=True,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as client:
        try:
            start = time.monotonic()
            for offset in range(count):
                time.sleep(max(0, start + offset / rate - time.monotonic()))
                check_guard()
                client.stdin.write(json.dumps([reading(first + offset)]) + "\n")
                client.stdin.flush()
            client.stdin.close()
            if client.wait(timeout=5):
                raise RuntimeError("MQTT publisher failed")
            return time.monotonic() - start, []
        finally:
            if client.poll() is None:
                client.kill()


def transform_send(path, key, first, count, rate):
    latencies = []
    start = time.monotonic()
    for offset in range(count):
        time.sleep(max(0, start + offset / rate - time.monotonic()))
        check_guard()
        row = reading(first + offset)
        payload = {"index": row["seq"], "temp_x2": row["temperature"] * 2,
                   "humid_x2": row["humidity"] * 2}
        sent = time.monotonic()
        request(path + "/data/ingest?" + urlencode({"key": key}), [payload])
        latencies.append(time.monotonic() - sent)
    return time.monotonic() - start, latencies


def revoke_mqtt_write(path, editable, token):
    request(path + "/edit", dict(editable, permissions=[{"role_id": GUEST, "operations": []}]), token)
    info = request(path + "/info", token=token)
    if any(perm["role_id"] == GUEST and perm["allow_write"]
           for perm in info["sensor_info"]["permissions"]):
        raise RuntimeError("Guest WRITE is still present")
    print(json.dumps({"mode": "mqtt", "guest_write_revoked": True}), flush=True)


def payload_boundary(token):
    sensor, path, keys = load["create_sensor"](token, f"Local payload {time.time_ns()}")
    expected = []
    results = []
    for seq, size in enumerate((255, 256, 257, 255, 256, 257)):
        check_guard()
        row = reading(seq)
        body = json.dumps([row]).encode().ljust(size, b" ")
        start = time.monotonic()
        try:
            request(path + "/data/ingest?" + urlencode({"key": keys["WRITE"]}), body)
            status = 200
        except HTTPError as exc:
            status = exc.code
        results.append({"bytes": size, "seq": seq, "status": status,
                        "request_ms": round((time.monotonic() - start) * 1000, 2)})
        if size <= 256:
            expected.append(row)
    rows = request(path + "/data/load?" + urlencode({"key": keys["READ"], "limit": 7}))
    actual = sorted(({f: row[f] for f in reading(0)} for row in rows), key=lambda row: row["seq"])
    exact = actual == expected
    passed = exact and [r["status"] for r in results] == [200, 200, 413] * 2
    print(json.dumps({"mode": "payload", "sensor_id": sensor, "probes": results,
                      "expected_rows": len(expected), "stored": len(actual),
                      "exact": exact, "passed": passed}), flush=True)
    return int(not passed)


def run(mode):
    if request("/api/healthchecker")["status"] != "success":
        raise RuntimeError("API not ready")
    token = request("/auth/dev/login", method="POST")["jwt"]
    if mode == "payload":
        return payload_boundary(token)
    name = f"Local {mode} {time.time_ns()}"
    editable = {"name": name, "permissions": [],
                "storage": {"variant": "DEFAULT", "params": {}}}
    permissions = [{"role_id": GUEST, "operations": ["WRITE"]}] if mode == "mqtt" else []
    sensor = request("/api/sensors/create",
                     dict(editable, columns=load["COLUMNS"], permissions=permissions),
                     token)["uuid"]
    path = f"/api/sensors/{sensor}"
    transform = None
    try:
        read = request(path + "/api_key/create",
                       {"name": "READ", "operation": "READ"}, token)["id"]
        if mode == "transform":
            write = request(path + "/api_key/create",
                            {"name": "WRITE", "operation": "WRITE"}, token)["id"]
            transform = request(path + "/transformers/create", {
                "name": name,
                "direction": "INBOUND",
                "script": "return data.map(r => ({seq:r.index, temperature:r.temp_x2/2, humidity:r.humid_x2/2}));",
            }, token)["uuid"]
            request(path + "/transformers/inbound", {"transformer": transform}, token)
        check_guard()
        query = urlencode({"key": read, "limit": 102})
        first = 0
        for phase, count in [("correctness", 1), ("bounded", 100)]:
            if mode == "mqtt":
                elapsed, latencies = mqtt_send(sensor, first, count, 10)
            else:
                elapsed, latencies = transform_send(path, write, first, count, 10)
            expected = [reading(seq) for seq in range(first + count)]
            deadline = time.monotonic() + 5
            wait_start = time.monotonic()
            while True:
                rows = request(path + "/data/load?" + query)
                actual = sorted(({f: row[f] for f in reading(0)} for row in rows),
                                key=lambda row: row["seq"])
                if len(actual) >= len(expected) or time.monotonic() >= deadline:
                    break
                time.sleep(.1)
            counts = Counter(row["seq"] for row in actual)
            exact = actual == expected
            print(json.dumps({"mode": mode, "phase": phase, "sensor_id": sensor,
                              "sent": count, "expected_cumulative": len(expected),
                              "stored_cumulative": len(actual), "exact": exact,
                              "missing": [r["seq"] for r in expected if not counts[r["seq"]]],
                              "duplicates": sorted(seq for seq in counts if counts[seq] > 1),
                              "send_seconds": round(elapsed, 4),
                              "post_send_readback_seconds": round(time.monotonic() - wait_start, 4),
                              "http_p95_ms": percentile_ms(latencies)}), flush=True)
            if not exact:
                return 1
            first += count
        return 0
    finally:
        if mode == "mqtt":
            current = request(path + "/info", token=token)["sensor_info"]
            request(path + "/edit", dict(editable, owner=current["owner"]), token)
            info = request(path + "/info", token=token)
            assert info["sensor_info"]["permissions"] == []
            print(json.dumps({"mode": mode, "guest_write_revoked": True}), flush=True)
        if transform:
            request(path + "/transformers/inbound", {"transformer": None}, token)
            request(path + f"/transformers/{transform}/delete", token=token, method="DELETE")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["mqtt", "transform", "payload"])
    args = parser.parse_args()
    try:
        raise SystemExit(run(args.mode))
    except Exception as exc:
        print(json.dumps({"mode": args.mode, "error": type(exc).__name__,
                          "http_status": exc.code if isinstance(exc, HTTPError) else None}))
        raise SystemExit(1)
