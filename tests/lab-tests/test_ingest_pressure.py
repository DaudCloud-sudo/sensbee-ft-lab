"""Exercise synchronized HTTP bursts and an optional short fixture-only table lock."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import math
import select
import subprocess
from threading import Barrier, Lock, Timer
import time
from common import SQL, cli, connect, emit, encode, fixture, parser, reading, sql


def observe(table=None):
    q = """SELECT state, coalesce(wait_event_type,'none'), coalesce(wait_event,'none'), count(*)
           FROM pg_stat_activity WHERE backend_type='client backend' AND pid<>pg_backend_pid()
           GROUP BY 1,2,3 ORDER BY 1,2,3;"""
    counts = sql(q).splitlines()
    lock_waiters = None
    if table:
        lock_waiters = int(sql(f"SELECT count(*) FROM pg_locks WHERE relation='{table}'::regclass AND NOT granted;"))
    return dict(pg_activity=counts, table_lock_waiters=lock_waiters, pool_acquire_metric="unavailable")


@contextmanager
def hold(f):
    table = f.verified_table()
    with subprocess.Popen(SQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as process:
        # PostgreSQL 17 enforces the whole transaction lifetime independently of the client.
        watchdog = Timer(4.8, lambda: process.kill() if process.poll() is None else None)
        watchdog.start()
        try:
            process.stdin.write(f"""SET lock_timeout='750ms'; SET statement_timeout='4s';
              SET idle_in_transaction_session_timeout='4s'; SET transaction_timeout='4.5s';
              BEGIN; LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE;
              SELECT 'locked|' || pg_backend_pid();
              SELECT pg_sleep(3); ROLLBACK;""")
            process.stdin.close()
            if not select.select([process.stdout], [], [], 2)[0]:
                raise RuntimeError("fixture lock handshake timed out")
            marker = process.stdout.readline().strip().split("|")
            if len(marker) != 2 or marker[0] != "locked" or not marker[1].isdigit():
                raise RuntimeError("fixture lock handshake missing")
            pid = int(marker[1])
            acquired = sql(f"SELECT count(*) FROM pg_locks WHERE pid={pid} AND relation='{table}'::regclass AND mode='AccessExclusiveLock' AND granted;")
            if acquired.strip() != "1":
                raise RuntimeError("fixture lock was not verified")
            emit(kind="lock_verified", table=f.table, db_pid=pid, nominal_seconds=3, max_seconds=5)
            yield table
        finally:
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            watchdog.cancel()
            gone = sql(f"SELECT count(*) FROM pg_locks WHERE relation='{table}'::regclass AND mode='AccessExclusiveLock';").strip() == "0"
            emit(kind="lock_cleanup", table=f.table, released=gone, session_exit=process.returncode)
            if not gone or process.returncode:
                raise RuntimeError("lock cleanup or session exit failed")


def record_wait(kind, table=None):
    try:
        stats = observe(table)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        emit(kind=kind, instrumentation_unavailable=type(exc).__name__)
    else:
        emit(kind=kind, **stats)


def percentile(values):
    return sorted(values)[math.ceil(len(values) * .95) - 1]


def burst(f, count, timeout, *, injected):
    barrier = Barrier(count + 1, timeout=3)
    mutex = Lock()
    running = peak = 0
    dispatched = 0.0

    def send(seq):
        nonlocal running, peak
        data = encode([reading(seq)])
        assert len(data) < 256
        barrier.wait()
        started = time.monotonic()
        with mutex:
            running += 1
            peak = max(peak, running)
        try:
            result = f.send(data, timeout)
        finally:
            with mutex:
                running -= 1
        return dict(sequence=seq, dispatch_ms=round((started - dispatched) * 1000, 2),
                    scheduled_ms=round((time.monotonic() - dispatched) * 1000, 2), **result)

    with ThreadPoolExecutor(max_workers=count) as pool:
        pending = [pool.submit(send, seq) for seq in range(count)]
        if injected:
            with hold(f) as table:
                dispatched = time.monotonic()
                barrier.wait()
                time.sleep(.15)
                record_wait("during_contention", table)
        else:
            dispatched = time.monotonic()
            barrier.wait()
            record_wait("during_burst")
        responses = [future.result(timeout=8) for future in pending]
    return responses, peak


def execute(args):
    sizes = [1, 5, 10, 20, 30, 40] if args.mode == "normal" else [10]
    api = connect(args, args.mode, posts=sum(sizes) + (1 if args.mode != "normal" else 0),
                  workers=max(sizes))
    for count in sizes:
        api.check()
        with fixture(api) as f:
            injected = args.mode != "normal"
            timeout = 1 if args.mode == "lock-timeout" else 5
            responses, peak = burst(f, count, timeout, injected=injected)
            acknowledged = {r["sequence"] for r in responses if r["status"] == 200}
            ambiguous = {r["sequence"] for r in responses if r["status"] is None}
            overload = {r["sequence"] for r in responses if r["status"] == 503}
            until = time.monotonic() + 5
            while True:
                actual = f.rows(range(count))
                stored = set(actual["sequences"])
                if not injected or stored == acknowledged | ambiguous or time.monotonic() >= until:
                    break
                time.sleep(.1)
            exact_stored = f.rows(stored)["exact"]
            if args.mode == "lock-timeout":
                assertion = bool(ambiguous) and all(r.get("transport") == "TimeoutError"
                   for r in responses if r["sequence"] in ambiguous)
                assertion &= stored <= acknowledged | ambiguous and acknowledged <= stored
                assertion &= not overload
            elif args.mode == "admission":
                assertion = bool(overload) and bool(acknowledged) and stored == acknowledged and not ambiguous
            else:
                assertion = stored == acknowledged == set(range(count))
            assertion &= len(acknowledged | ambiguous | overload) == count and exact_stored
            emit(kind="burst", mode=args.mode, concurrency=count, client_inflight_peak=peak,
                 request_p95_ms=percentile([r["request_ms"] for r in responses]),
                 schedule_p95_ms=percentile([r["scheduled_ms"] for r in responses]),
                 responses=responses, acknowledged=sorted(acknowledged),
                 ambiguous_at_timeout=sorted(ambiguous), ambiguous_stored=sorted(ambiguous & stored),
                 ambiguous_absent_at_drain_deadline=sorted(ambiguous - stored),
                 rejected_503=sorted(overload), rows=actual, stored_values_exact=exact_stored, assertion=assertion)
            if not assertion:
                return False
            if injected:
                recovery = f.send(encode([reading(100)]))
                check = f.rows(stored | {100})
                emit(kind="recovery", response=recovery, rows=check)
                if recovery["status"] != 200 or not check["exact"]:
                    return False
        api.check()
    return True


p = parser(__doc__)
p.add_argument("--mode", choices=["normal", "lock", "lock-timeout", "admission"], default="normal")
if __name__ == "__main__":
    raise SystemExit(cli(p, execute))
