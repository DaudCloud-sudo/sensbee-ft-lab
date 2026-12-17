"""Bounded HTTP baseline for the native SensBee guest. Run with Python 3."""
import argparse
from collections import Counter
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
from threading import BoundedSemaphore
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, ProxyHandler, build_opener

API = "http://127.0.0.1:18080"
COLUMNS = [
    {"name": name, "val_type": kind, "val_unit": unit, "val_ingest": "LITERAL"}
    for name, kind, unit in [
        ("seq", "INT", "number"),
        ("temperature", "FLOAT", "celsius"),
        ("humidity", "FLOAT", "percent"),
    ]
]


def request(path, body=None, token=None, method=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = token
    payload = body
    if body is not None and not isinstance(body, bytes):
        payload = json.dumps(body).encode()
    req = Request(API + path, data=payload, headers=headers, method=method)
    with build_opener(ProxyHandler({})).open(req, timeout=3) as response:
        data = response.read()
        return json.loads(data) if data else None


def create_sensor(token, name, cleanup=None):
    sensor = request("/api/sensors/create", {
        "name": name, "permissions": [], "columns": COLUMNS,
        "storage": {"variant": "DEFAULT", "params": {}},
    }, token)["uuid"]
    path = f"/api/sensors/{sensor}"
    keys = {}
    for op in ("READ", "WRITE"):
        key = request(path + "/api_key/create", {"name": op, "operation": op}, token)["id"]
        keys[op] = key
        if cleanup is not None:
            cleanup.callback(request, path + f"/api_key/{key}/delete", token=token, method="DELETE")
    return sensor, path, keys


def reading(seq):
    return {"seq": seq, "temperature": 20 + seq % 12 / 2, "humidity": 40 + seq % 20 / 2}


def send(sensor, rows, due):
    _, path, keys = sensor
    start = time.monotonic()
    try:
        request(path + "/data/ingest?" + urlencode({"key": keys["WRITE"]}), rows)
        error = None
    except Exception as exc:
        error = type(exc).__name__
        if isinstance(exc, TimeoutError) or (
            isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)
        ):
            error = "TimeoutError"
        if hasattr(exc, "code"):
            error += f"_{exc.code}"
    return time.monotonic() - start, start - due, error


def percentile_ms(values):
    return round(sorted(values)[math.ceil(len(values) * 0.95) - 1] * 1000, 2) if values else None


def run_stage(token, rate, seconds, sensor_count, workers, batch):
    label = time.time_ns()
    with ExitStack() as cleanup:
        sensors = [create_sensor(token, f"Load {label} {i}", cleanup) for i in range(sensor_count)]
        result = measure(rate, seconds, sensors, workers, batch)
        print(json.dumps(result), flush=True)
    return {"passed": result["passed"], "api_keys_revoked": True}


def measure(rate, seconds, sensors, workers, batch):
    sensor_count = len(sensors)
    total = rate * seconds
    slots = BoundedSemaphore(workers * 2)
    stop_file = os.environ.get("SENSBEE_LOAD_STOP")
    stop_reason = None
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = []
        start = time.monotonic()
        for post in range(total):
            due = start + post / rate
            time.sleep(max(0, due - time.monotonic()))
            if stop_file and Path(stop_file).is_file():
                stop_reason = "guest_guard"
                break
            if time.monotonic() >= start + seconds:
                stop_reason = "dispatch_window_exceeded"
                break
            if post % rate == 0:
                with open("/proc/meminfo") as meminfo:
                    available = next(int(line.split()[1]) for line in meminfo if line.startswith("MemAvailable:"))
                if available < 1024**2:
                    stop_reason = "low_available_memory"
                    break
            if not slots.acquire(blocking=False):
                stop_reason = "client_queue_full"
                break
            rows = [reading(seq) for seq in range(post * batch, (post + 1) * batch)]
            future = pool.submit(send, sensors[post % sensor_count], rows, due)
            future.add_done_callback(lambda _: slots.release())
            pending.append(future)
        results = [future.result() for future in pending]
        elapsed = max(seconds, time.monotonic() - start)

    errors = Counter(error for _, _, error in results if error)
    successful = len(results) - sum(errors.values())
    achieved = successful / elapsed
    if stop_file and Path(stop_file).is_file():
        stop_reason = "guest_guard"
    if not stop_reason and not errors and achieved < rate * 0.98:
        stop_reason = "rate_shortfall"
    stored = 0
    exact = True
    missing = []
    duplicates = []
    readback_error = None
    for i, (_, path, keys) in enumerate(sensors):
        expected = [reading(seq) for post in range(i, total, sensor_count)
                    for seq in range(post * batch, (post + 1) * batch)]
        query = urlencode({"key": keys["READ"], "limit": len(expected) + 1})
        try:
            rows = request(path + "/data/load?" + query)
            actual = [{field: row[field] for field in reading(0)} for row in rows]
        except Exception as exc:
            readback_error = type(exc).__name__
            exact = False
            continue
        stored += len(rows)
        counts = Counter(row["seq"] for row in actual)
        missing.extend(row["seq"] for row in expected if not counts[row["seq"]])
        duplicates.extend(sorted(seq for seq, count in counts.items() if count > 1))
        exact &= sorted(actual, key=lambda row: row["seq"]) == expected
    return {
        "target_requests_per_second": rate,
        "completed_ok_per_second": round(achieved, 2),
        "stage_started_utc": started,
        "stage_finished_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "scheduled_seconds": seconds,
        "throughput_window_seconds": round(elapsed, 4),
        "max_workers": workers,
        "sensor_count": sensor_count,
        "batch": batch,
        "planned_posts": total,
        "sent": len(results),
        "successful": successful,
        "expected_rows": total * batch,
        "stop_reason": stop_reason,
        "stored": stored if readback_error is None else None,
        "missing_sequences": missing if readback_error is None else None,
        "duplicate_sequences": duplicates if readback_error is None else None,
        "readback_error": readback_error,
        "p95_request_ms": percentile_ms([latency for latency, _, _ in results]),
        "p95_dispatch_lag_ms": percentile_ms([lag for _, lag, _ in results]),
        "max_dispatch_lag_ms": round(max((lag for _, lag, _ in results), default=0) * 1000, 2),
        "p95_schedule_to_response_ms": percentile_ms([lag + latency for latency, lag, _ in results]),
        "errors": errors,
        "exact_readback": exact,
        "sensor_ids": [sensor[0] for sensor in sensors],
        "passed": len(results) == total and not errors and exact and stop_reason is None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rates", nargs="+", type=int, default=[1, 5, 10])
    parser.add_argument("--seconds", type=int, default=5)
    parser.add_argument("--sensors", type=int, default=3)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--batch", type=int, default=1)
    args = parser.parse_args()
    if (not 1 <= args.seconds <= 30 or not 1 <= args.sensors <= 12 or not 1 <= args.batch <= 8
        or not 1 <= args.workers <= 32 or len(args.rates) > 8
        or any(not 1 <= rate <= 300 or rate * args.seconds > 6000 for rate in args.rates)
        or sum(args.rates) * args.seconds * args.batch > 30000
        or any(rate * args.seconds * args.batch > 30000 for rate in args.rates)
        or args.rates != sorted(set(args.rates))):
        parser.error("Use increasing rates and stay within 300 requests/s, 6000 POSTs per stage and 30000 rows per run.")
    try:
        if request("/api/healthchecker")["status"] != "success":
            raise RuntimeError("Health check failed")
        token = request("/auth/dev/login", method="POST")["jwt"]
    except Exception as exc:
        print(json.dumps({"preflight_error": type(exc).__name__}), flush=True)
        return 1
    last_pass = None
    first_failed = None
    for rate in args.rates:
        try:
            result = run_stage(token, rate, args.seconds, args.sensors, args.workers, args.batch)
        except Exception as exc:
            result = {"target_requests_per_second": rate, "passed": False,
                      "setup_or_stage_error": type(exc).__name__}
        print(json.dumps(result), flush=True)
        if not result["passed"]:
            first_failed = rate
            break
        last_pass = rate
    print(json.dumps({"last_passing_target": last_pass, "first_failed_target": first_failed}))
    return int(first_failed is not None)


if __name__ == "__main__":
    raise SystemExit(main())
