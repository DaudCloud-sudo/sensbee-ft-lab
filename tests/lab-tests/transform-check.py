"""Measure one synthetic transformed sensor on the guarded Compose lab."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import subprocess
import time
from uuid import uuid4
from datetime import datetime, timezone

from common import cli, connect, emit, encode, fixture, parser, reading, stamp

WORKER = "sb-service-transform"
SCRIPT = """return data.map(r => {
  if (r.reject) throw new Error("intentional test script error");
  return {sequence:r.index, temperature:r.temp_x2/2, humidity:r.humid_x2/2};
});"""
# Fault script (F1, F5, F6). Separate so the earlier modes keep their exact script.
# spin: endless loop (F5). busy_ms: bounded busy wait below Node's 1000 ms timeout (F1, F5 slow, F6).
FAULT_SCRIPT = """return data.map(r => {
  if (r.spin) { while (true) {} }
  if (r.busy_ms) { const end = Date.now() + r.busy_ms; while (Date.now() < end) {} }
  return {sequence:r.index, temperature:r.temp_x2/2, humidity:r.humid_x2/2};
});"""

# F4 only: alloc_mb allocates about that many MB inside the 128 MB isolate.
MEM_SCRIPT = """return data.map(r => {
  if (r.alloc_mb) { const keep = []; for (let i = 0; i < r.alloc_mb; i++) keep.push(new Array(131072).fill(i)); }
  return {sequence:r.index, temperature:r.temp_x2/2, humidity:r.humid_x2/2};
});"""


def send(sensor, n, phase, reject=False, timeout=3, **extra):
    expected = reading(n)
    fields = dict(index=n, temp_x2=expected["temperature"] * 2,
                  humid_x2=expected["humidity"] * 2, reject=reject)
    fields.update(extra)
    body = encode([fields])
    result = sensor.send(body, timeout=timeout)
    emit(kind="transformed_post", phase=phase, sequence=n, **result)
    return result["status"]


def lifecycle(action):
    command = ["docker", "compose", action]
    if action == "kill":
        command.extend(["--signal", "SIGKILL"])
    if action == "stop":
        command.extend(["--timeout", "3"])
    command.append(WORKER)
    start = time.monotonic()
    result = subprocess.run(command, capture_output=True, timeout=12)
    emit(kind="worker_lifecycle", action=action, exit_code=result.returncode,
         elapsed_ms=round((time.monotonic() - start) * 1000, 2))
    result.check_returncode()


def worker_state(label):
    cid = subprocess.run(["docker", "compose", "ps", "-aq", WORKER], capture_output=True,
                         text=True, timeout=10, check=True).stdout.strip()
    out = subprocess.run(["docker", "inspect", "--format",
                          "{{.State.Status}} {{.State.StartedAt}} {{.RestartCount}} {{.State.ExitCode}} {{.State.OOMKilled}}",
                          cid], capture_output=True, text=True, timeout=10, check=True).stdout.split()
    state = dict(zip(("status", "started_at", "restart_count", "exit_code", "oom_killed"), out))
    emit(kind="worker_state", label=label, **state)
    return state


def worker_log(since):
    out = subprocess.run(["docker", "compose", "logs", "--no-color", "--since", since, WORKER],
                         capture_output=True, text=True, timeout=10).stdout.splitlines()
    keep = [l for l in out if any(k in l for k in ("Transform", "connected", "rror", "timed out", "compiled"))]
    emit(kind="worker_log", since=since, lines=keep[-80:], total_lines=len(out))


def recover(sensor, expected, first):
    start = time.monotonic()
    successful_seq = None
    for n in range(first, first + 8):
        if send(sensor, n, "recovery") == 200:
            expected.append(n)
            successful_seq = n
            break
        time.sleep(2)
    emit(kind="recovery", first_http_200_sequence=successful_seq,
         probe_elapsed_ms=round((time.monotonic() - start) * 1000, 2))
    return successful_seq


def run_endless(sensor):
    """F5: endless loop in an assigned script; Node must survive and keep serving."""
    since = stamp()
    before = worker_state("before")
    spin = send(sensor, 2, "endless-alone", timeout=10, spin=True)
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(send, sensor, 3, "endless-concurrent", timeout=10, spin=True)
        time.sleep(0.1)
        b = pool.submit(send, sensor, 4, "normal-during-endless", timeout=10)
        spin2, normal_during = a.result(), b.result()
    after_status = send(sensor, 5, "after-endless")
    after = worker_state("after")
    expected = [0, 1, 5] + ([4] if normal_during == 200 else [])
    time.sleep(2)  # late-write window
    rows = sensor.rows(expected)
    emit(kind="final_readback", **rows)
    worker_log(since)
    same_process = before["started_at"] == after["started_at"] and after["status"] == "running"
    emit(kind="endless_outcome", spin_statuses=[spin, spin2], normal_during_status=normal_during,
         after_status=after_status, worker_same_process=same_process,
         spin_rows_stored=[s for s in (2, 3) if s in rows["sequences"]])
    return (spin != 200 and spin2 != 200 and after_status == 200 and same_process
            and rows["exact"])


def run_kill(sensor):
    """F1: SIGKILL the worker while it executes a job; observe the reply and the row."""
    since = stamp()
    worker_state("before")
    try:
        with ThreadPoolExecutor(1) as pool:
            inflight = pool.submit(send, sensor, 2, "in-flight-at-kill", timeout=15, busy_ms=800)
            time.sleep(0.3)
            lifecycle("kill")
            worker_state("after-kill")
            inflight_status = inflight.result()
        emit(kind="kill_readback", **sensor.rows([0, 1]))
    finally:
        lifecycle("start")
    worker_state("after-start")
    expected = [0, 1]
    recovered = recover(sensor, expected, 3)
    time.sleep(3)  # late-write window
    rows = sensor.rows(expected)
    emit(kind="final_readback", **rows)
    worker_log(since)
    stored = 2 in rows["sequences"]
    # Requirement: the in-flight reading is either stored once with HTTP 200,
    # or the client got a clear error and nothing was stored. Silence + loss fails.
    inflight_ok = (inflight_status == 200 and stored) or (
        inflight_status is not None and inflight_status != 200 and not stored)
    emit(kind="kill_outcome", inflight_status=inflight_status,
         inflight_row_stored=stored, inflight_ok=inflight_ok, recovered_sequence=recovered)
    return inflight_ok and recovered is not None and rows["exact"]


@contextmanager
def assigned(api, sensor, script):
    """Create an INBOUND transformer, assign it to the sensor, remove it afterwards."""
    path = sensor.path
    transformer = api.json(path + "/transformers/create", dict(
        name="Lab transform " + datetime.now(timezone.utc).strftime("%H%M%S%f"),
        direction="INBOUND", script=script), authenticated=True)["uuid"]
    try:
        api.json(path + "/transformers/inbound", {"transformer": transformer}, authenticated=True)
        yield transformer
    finally:
        api.json(path + "/transformers/inbound", {"transformer": None}, authenticated=True)
        api.json(path + f"/transformers/{transformer}/delete", method="DELETE", authenticated=True)
        emit(kind="transformer_cleanup", detached=True, deleted=True)


def run_slow(api, sensor):
    """F5 (slow): a slow script (900 ms, under the 1 s limit) receives a burst of readings.
    Sensor A uses the slow script; sensor B has its own fast script and sends during the burst.
    Requirement Q3: B must not wait for A. All readings must be stored exactly once."""
    with fixture(api) as other, assigned(api, other, SCRIPT):
        b_warm = send(other, 0, "b-first-use")
        burst = list(range(2, 7))
        with ThreadPoolExecutor(len(burst) + 1) as pool:
            slow = [pool.submit(send_timed, sensor, n, "a-slow-burst", timeout=15, busy_ms=900)
                    for n in burst]
            time.sleep(0.2)
            fast = pool.submit(send_timed, other, 1, "b-during-burst", timeout=15)
            slow, fast = [f.result() for f in slow], fast.result()
        time.sleep(1)  # late-write window
        a_rows = sensor.rows([0, 1] + burst)
        b_rows = other.rows([0, 1])
        emit(kind="final_readback", sensor="A", **a_rows)
        emit(kind="final_readback", sensor="B", **b_rows)
    a_ms = sorted(r["request_ms"] for r in slow)
    emit(kind="slow_outcome", a_statuses=[r["status"] for r in slow], a_latency_ms_sorted=a_ms,
         a_serialized=a_ms[-1] > 900 * (len(burst) - 1), b_status=fast["status"],
         b_latency_ms=fast["request_ms"], b_warm_status=b_warm)
    return (all(r["status"] == 200 for r in slow) and fast["status"] == 200
            and fast["request_ms"] < 500 and a_rows["exact"] and b_rows["exact"])


def send_timed(sensor, n, phase, timeout=3, **extra):
    """Like send(), but returns the whole result so latency can be compared."""
    expected = reading(n)
    fields = dict(index=n, temp_x2=expected["temperature"] * 2,
                  humid_x2=expected["humidity"] * 2, reject=False)
    fields.update(extra)
    result = sensor.send(encode([fields]), timeout=timeout)
    emit(kind="transformed_post", phase=phase, sequence=n, **result)
    return result


def health(api, label):
    try:
        status, _, ms = api.call("/api/healthchecker", timeout=3)
    except (TimeoutError, OSError) as exc:
        status, ms = None, type(exc).__name__
    emit(kind="api_health", label=label, status=status, request_ms=ms)
    return status


def run_hang(api, sensor):
    """F2: the worker process is alive but frozen (docker pause), so it never answers.
    Shows what a client sees, whether the rest of the API still works, and what happens
    to the waiting job, and to a client retry of it, once the worker runs again."""
    since = stamp()
    worker_state("before")
    try:
        lifecycle("pause")
        worker_state("after-pause")
        health_during = health(api, "during-hang")
        hung = send_timed(sensor, 2, "during-hang", timeout=15)
        # A normal client that got no answer retries the same reading.
        retry = send_timed(sensor, 2, "client-retry-during-hang", timeout=5)
        emit(kind="hang_readback", **sensor.rows([0, 1]))
    finally:
        lifecycle("unpause")
    worker_state("after-unpause")
    after = send_timed(sensor, 3, "after-unpause", timeout=10)
    time.sleep(3)  # late-write window: do the queued jobs run after the clients gave up?
    rows = sensor.rows([0, 1, 3])
    emit(kind="final_readback", **rows)
    worker_log(since)
    late = rows["sequences"].count(2)
    # Requirement Q4: a clear answer within a deadline. Q1/Q2: stored once or clearly not stored.
    emit(kind="hang_outcome", hung_status=hung["status"], hung_ms=hung["request_ms"],
         retry_status=retry["status"], api_health_during_hang=health_during,
         after_unpause_status=after["status"], rows_for_hung_reading=late)
    answered = hung["status"] is not None
    consistent = (hung["status"] == 200 and late == 1) or (hung["status"] != 200 and late == 0)
    return answered and consistent and after["status"] == 200 and 3 in rows["sequences"]

def plain_send(sensor, n, phase, timeout=3):
    """Ingest without a transformer: shows whether non-transform ingest is affected."""
    result = sensor.send(encode([reading(n)]), timeout=timeout)
    emit(kind="plain_post", phase=phase, sequence=n, **result)
    return result


def wait_rows(sensor, expected, settle_s=6, limit_s=60):
    """Poll until the stored row count stops changing for settle_s (late writes after recovery)."""
    start, last, stable_since = time.monotonic(), None, time.monotonic()
    while time.monotonic() - start < limit_s:
        rows = sensor.rows(expected, max_rows=500)
        if rows["stored"] != last:
            last, stable_since = rows["stored"], time.monotonic()
        elif time.monotonic() - stable_since >= settle_s:
            break
        time.sleep(1)
    emit(kind="rows_settled", stored=last, waited_ms=round((time.monotonic() - start) * 1000))
    return rows


def run_burst(api, sensor, burst=130):
    """F3: many readings while Node is down. Rust's job channel holds 100; what happens to
    the rest, to the clients, to the rest of the API, and to readings after Node is back?"""
    since = stamp()
    seqs = list(range(2, 2 + burst))
    with fixture(api) as plain:
        plain_send(plain, 0, "plain-before")
        try:
            lifecycle("stop")
            with ThreadPoolExecutor(burst) as pool:
                futures = [pool.submit(send_timed, sensor, n, "burst-while-down", timeout=8) for n in seqs]
                time.sleep(2)
                health_during = health(api, "during-burst")
                plain_during = plain_send(plain, 1, "plain-during-burst")
                results = [f.result() for f in futures]
            emit(kind="outage_readback", stored=sensor.rows([0, 1], max_rows=500)["stored"])
        finally:
            lifecycle("start")
        start = time.monotonic()
        after = send_timed(sensor, 2 + burst, "after-restart", timeout=60)
        emit(kind="first_after_restart", status=after["status"],
             since_start_ms=round((time.monotonic() - start) * 1000))
        expected = [0, 1] + seqs + [2 + burst]
        rows = wait_rows(sensor, expected)
        emit(kind="final_readback", **{k: v for k, v in rows.items() if k != "values"})
        plain_rows = plain.rows([0, 1])
        emit(kind="final_readback", sensor="plain", **plain_rows)
    worker_log(since)
    statuses = Counter(str(r["status"]) for r in results)
    answered_ok = [n for n, r in zip(seqs, results) if r["status"] == 200]
    unanswered_stored = [n for n, r in zip(seqs, results) if r["status"] != 200 and n in rows["sequences"]]
    emit(kind="burst_outcome", burst=burst, client_statuses=dict(statuses),
         stored_of_burst=len([n for n in seqs if n in rows["sequences"]]),
         missing=rows["missing"], duplicates=rows["duplicates"],
         failed_but_stored=len(unanswered_stored), api_health_during=health_during,
         plain_ingest_during=plain_during["status"], plain_ingest_ms=plain_during["request_ms"],
         after_restart_status=after["status"])
    # Q1 no loss, Q2 once, Q4 every client told the truth (200 = stored, error = not stored).
    truthful = not unanswered_stored and all(n in rows["sequences"] for n in answered_ok)
    return truthful and not rows["missing"] and not rows["duplicates"] and after["status"] == 200


def backend_id():
    return subprocess.run(["docker", "compose", "ps", "-aq", "sb-sensbee"], capture_output=True,
                          text=True, timeout=10, check=True).stdout.strip()


def backend_restart(api, cid):
    start = time.monotonic()
    subprocess.run(["docker", "start", cid], capture_output=True, timeout=30, check=True)
    while time.monotonic() - start < 60:
        if health(api, "restart-probe") == 200:
            break
        time.sleep(1)
    ms = round((time.monotonic() - start) * 1000)
    # Login tokens live in an in-process cache (token_cache.rs), so a restart invalidates them.
    old_token_status = api.call("/auth/validate", authenticated=True)[0]
    api.token = api.json("/auth/dev/login", method="POST")["jwt"]
    emit(kind="backend_restarted", healthy_after_ms=ms, old_token_status=old_token_status, relogin=True)
    return ms


# Kill moments after the request starts (seconds). The script busy-waits 900 ms, so the
# insert commits at about 0.91 s: early kills hit before the commit, the dense middle
# races the commit/reply window, the last is after the reply (control).
# docker kill lands about 45 ms after it is sent (8 Dec calibration run), so the dense part targets
# kills landing between ~0.90 and ~0.92 s. 0.3 = clearly before the commit, 1.5 = after the reply.
KILL_AT = [0.3] + [round(0.852 + 0.002 * i, 3) for i in range(13)] + [1.5]


def run_backend_kill(api, sensor):
    """F6: SIGKILL the Rust backend while it handles a transformed reading, at several moments.
    A normal client retries any reading that did not get HTTP 200. Requirement: every reading
    ends up stored exactly once."""
    since = stamp()
    cid = backend_id()
    trials, expected = [], [0, 1]
    for i, at in enumerate(KILL_AT):
        n = 2 + i
        expected.append(n)
        with ThreadPoolExecutor(1) as pool:
            start = time.monotonic()
            fut = pool.submit(send_timed, sensor, n, f"kill-at-{at}", timeout=10, busy_ms=900)
            time.sleep(max(0.0, at - (time.monotonic() - start)))
            kill_sent = round((time.monotonic() - start) * 1000)
            subprocess.run(["docker", "kill", "--signal", "SIGKILL", cid], capture_output=True, timeout=10)
            kill_done = round((time.monotonic() - start) * 1000)
            first = fut.result()
        restart_ms = backend_restart(api, cid)
        stored_before_retry = sensor.rows(expected, max_rows=500)["sequences"].count(n)
        retry = None
        if first["status"] != 200:
            retry = send_timed(sensor, n, f"client-retry-{at}", timeout=15, busy_ms=900)
        stored = sensor.rows(expected, max_rows=500)["sequences"].count(n)
        kind = ("answered-200" if first["status"] == 200 else
                "committed-no-reply" if stored_before_retry else "not-committed")
        trial = dict(sequence=n, kill_at_ms=kill_sent, kill_done_ms=kill_done,
                     first_status=first["status"], first_ms=first["request_ms"],
                     stored_before_retry=stored_before_retry,
                     retry_status=retry and retry["status"], rows_after_retry=stored,
                     category=kind, restart_ms=restart_ms)
        emit(kind="kill_trial", **trial)
        trials.append(trial)
    time.sleep(2)
    rows = sensor.rows(expected, max_rows=500)
    emit(kind="final_readback", **{k: v for k, v in rows.items() if k != "values"})
    worker_log(since)
    emit(kind="backend_kill_outcome",
         categories=dict(Counter(t["category"] for t in trials)),
         duplicates=rows["duplicates"], missing=rows["missing"])
    return not rows["duplicates"] and not rows["missing"]


def retrying_client(api, sensor, n, busy_ms=0, give_up_s=30, timeout=10):
    """A well-behaved sensor: one ingest_id per reading; on a timeout or error it waits 1 s and retries the
    same reading, for up to 30 s. Returns every attempt so we can see how long the client waited each time."""
    expected = reading(n)
    fields = dict(index=n, temp_x2=expected["temperature"] * 2, humid_x2=expected["humidity"] * 2,
                  reject=False, busy_ms=busy_ms)
    body, ingest_id, tries = encode([fields]), f"lab-{uuid4().hex}", []
    start = time.monotonic()
    while True:
        r = sensor.send(body, timeout=timeout, ingest_id=ingest_id)
        tries.append((r["status"], r["request_ms"]))
        if r["status"] == 200 or time.monotonic() - start > give_up_s:
            break
        time.sleep(1)
    out = dict(sequence=n, attempts=len(tries), statuses=[t[0] for t in tries],
               longest_wait_ms=max(t[1] for t in tries), total_ms=round((time.monotonic() - start) * 1000),
               ok=tries[-1][0] == 200)
    emit(kind="client", **out)
    return out


def run_exactly_once(api, sensor):
    """Acceptance test for the redesign: whatever fails, every reading from a retrying client is stored
    exactly once, and no single request waits longer than a deadline. Four faults in a row:
    A worker killed mid-job (F1) · B worker frozen (F2) · C worker down during a burst (F3) ·
    D backend killed around the commit (F6)."""
    since = stamp()
    clients, seq = [], iter(range(2, 1000))

    def start(pool, phase, count, busy_ms=0):
        fs = [(phase, pool.submit(retrying_client, api, sensor, next(seq), busy_ms)) for _ in range(count)]
        clients.extend(fs)
        return [f for _, f in fs]

    with ThreadPoolExecutor(40) as pool:
        emit(kind="phase", name="A-worker-killed-mid-job")
        fs = start(pool, "A", 1, busy_ms=800)
        time.sleep(0.3)
        lifecycle("kill")
        time.sleep(2)
        lifecycle("start")
        [f.result() for f in fs]

        emit(kind="phase", name="B-worker-frozen-12s")
        lifecycle("pause")
        fs = start(pool, "B", 4)
        time.sleep(12)
        lifecycle("unpause")
        [f.result() for f in fs]

        emit(kind="phase", name="C-worker-down-burst-30")
        lifecycle("stop")
        fs = start(pool, "C", 30)
        time.sleep(10)
        lifecycle("start")
        [f.result() for f in fs]

        emit(kind="phase", name="D-backend-killed-around-commit")
        cid = backend_id()
        for at in (0.3, 0.86, 0.87, 0.88, 1.5):
            fs = start(pool, "D", 1, busy_ms=900)
            time.sleep(at)
            subprocess.run(["docker", "kill", "--signal", "SIGKILL", cid], capture_output=True, timeout=10)
            time.sleep(1.5)
            backend_restart(api, cid)
            [f.result() for f in fs]

    results = [(phase, f.result()) for phase, f in clients]
    expected = [0, 1] + [r["sequence"] for _, r in results]
    rows = wait_rows(sensor, expected)
    emit(kind="final_readback", **{k: v for k, v in rows.items() if k != "values"})
    worker_log(since)
    per_phase = {}
    for phase, r in results:
        d = per_phase.setdefault(phase, dict(readings=0, stored_once=0, duplicates=0, missing=0,
                                             gave_up=0, max_attempts=0, longest_wait_ms=0))
        count = rows["sequences"].count(r["sequence"])
        d["readings"] += 1
        d["stored_once"] += count == 1
        d["duplicates"] += max(0, count - 1)
        d["missing"] += count == 0
        d["gave_up"] += not r["ok"]
        d["max_attempts"] = max(d["max_attempts"], r["attempts"])
        d["longest_wait_ms"] = max(d["longest_wait_ms"], r["longest_wait_ms"])
    for phase, d in per_phase.items():
        emit(kind="phase_outcome", phase=phase, **d)
    longest = max(r["longest_wait_ms"] for _, r in results)
    emit(kind="exactly_once_outcome", readings=len(results), duplicates=rows["duplicates"],
         missing=rows["missing"], all_clients_got_200=all(r["ok"] for _, r in results),
         longest_single_wait_ms=longest)
    # Q1 + Q2: exactly once. Q4: no request hangs beyond the 5 s deadline plus margin (client timeout is 10 s).
    return (not rows["duplicates"] and not rows["missing"] and all(r["ok"] for _, r in results)
            and longest < 7000)


def run_memory(api, sensor):
    """F4: one reading makes the script exceed the 128 MB isolate limit. Do later normal readings for the
    same script still work (or is the disposed isolate kept in Node's cache), is another sensor affected,
    and does Node survive?"""
    since = stamp()
    before = worker_state("before")
    with fixture(api) as other, assigned(api, other, SCRIPT):
        b0 = send(other, 0, "b-first-use")
        hog = send_timed(sensor, 2, "alloc-300mb", timeout=15, alloc_mb=300)
        later = [send_timed(sensor, n, "same-script-after", timeout=10) for n in (3, 4, 5)]
        b1 = send(other, 1, "b-after")
        b_rows = other.rows([0, 1])
        emit(kind="final_readback", sensor="B", **b_rows)
    after = worker_state("after")
    expected = [0, 1] + [n for n, r in zip((3, 4, 5), later) if r["status"] == 200]
    rows = sensor.rows(expected)
    emit(kind="final_readback", sensor="A", **rows)
    worker_log(since)
    same_process = before["started_at"] == after["started_at"] and after["status"] == "running"
    emit(kind="memory_outcome", hog_status=hog["status"], hog_ms=hog["request_ms"],
         same_script_after=[r["status"] for r in later], other_sensor=[b0, b1],
         worker_same_process=same_process, hog_row_stored=2 in rows["sequences"])
    # Requirement: the bad reading is refused, but the script and everything else keep working.
    return (hog["status"] not in (200, None) and all(r["status"] == 200 for r in later)
            and b1 == 200 and same_process and rows["exact"] and b_rows["exact"])


def run_fault(sensor, expected):
    # Restore the worker even if the outage probe fails or is interrupted.
    try:
        lifecycle("stop")
        outage = send(sensor, 3, "worker-stopped")
        emit(kind="outage_readback", **sensor.rows(expected))
    finally:
        lifecycle("start")
    start = time.monotonic()
    successful_seq = None
    for n in range(4, 12):
        if send(sensor, n, "recovery") == 200:
            expected.append(n)
            successful_seq = n
            break
        time.sleep(2)
    emit(kind="recovery", first_http_200_sequence=successful_seq,
         probe_elapsed_ms=round((time.monotonic() - start) * 1000, 2))
    # Give late writes a brief observation window. All attempts have distinct sequences.
    time.sleep(2)
    rows = sensor.rows(expected)
    emit(kind="final_readback", **rows)
    return outage != 200 and successful_seq is not None and rows["exact"]


def execute(args):
    fault = args.mode == "transform-fault"
    extra = args.mode in ("transform-endless", "transform-kill", "transform-slow", "transform-hang",
                          "transform-burst", "transform-backend-kill", "exactly-once", "transform-memory")
    posts = dict(transform_fault=13, transform_endless=6, transform_kill=11, transform_slow=9,
                 transform_hang=5, transform_burst=136, transform_backend_kill=34,
                 exactly_once=200, transform_memory=8).get(
        args.mode.replace("-", "_"), 2)
    workers = dict(transform_slow=6, transform_burst=132, exactly_once=40).get(args.mode.replace("-", "_"), 2 if extra else 1)
    api = connect(args, args.mode, posts=posts, workers=workers)
    with fixture(api) as sensor:
        path = sensor.path
        transformer = api.json(path + "/transformers/create", dict(
            name="Lab transform " + datetime.now(timezone.utc).strftime("%H%M%S"),
            direction="INBOUND", script=MEM_SCRIPT if args.mode == "transform-memory" else FAULT_SCRIPT if extra else SCRIPT),
            authenticated=True)["uuid"]
        try:
            api.json(path + "/transformers/inbound", {"transformer": transformer}, authenticated=True)
            statuses = [send(sensor, n, phase) for n, phase in enumerate(("first-use", "repeat"))]
            rows = sensor.rows([0, 1])
            emit(kind="roundtrip_readback", **rows)
            if statuses != [200, 200] or not rows["exact"]:
                return False
            if args.mode == "transform-endless":
                return run_endless(sensor)
            if args.mode == "transform-kill":
                return run_kill(sensor)
            if args.mode == "transform-slow":
                return run_slow(api, sensor)
            if args.mode == "transform-hang":
                return run_hang(api, sensor)
            if args.mode == "transform-burst":
                return run_burst(api, sensor)
            if args.mode == "transform-backend-kill":
                return run_backend_kill(api, sensor)
            if args.mode == "exactly-once":
                return run_exactly_once(api, sensor)
            if args.mode == "transform-memory":
                return run_memory(api, sensor)
            if not fault:
                return True
            rejected = send(sensor, 2, "script-error", reject=True)
            rows = sensor.rows([0, 1])
            emit(kind="script_error_readback", **rows)
            recovered = run_fault(sensor, [0, 1])
            return recovered and rejected != 200 and rows["exact"]
        finally:
            api.json(path + "/transformers/inbound", {"transformer": None}, authenticated=True)
            api.json(path + f"/transformers/{transformer}/delete", method="DELETE", authenticated=True)
            emit(kind="transformer_cleanup", detached=True, deleted=True)


p = parser(__doc__)
p.add_argument("mode", choices=["transform-check", "transform-fault", "transform-endless", "transform-kill",
                                    "transform-slow", "transform-hang", "transform-burst",
                                    "transform-backend-kill", "exactly-once",
                                    "transform-memory"])
if __name__ == "__main__":
    raise SystemExit(cli(p, execute))
