"""Distinguish a deferred COMMIT failure from an HTTP success on a fresh fixture."""
from datetime import datetime, timezone
import re
import uuid
from common import cli, connect, emit, encode, fixture, parser, reading, sql


def db_evidence(since, constraint):
    # PostgreSQL may log to stderr. Use a merged stream, containing only filtered output.
    import subprocess
    p = subprocess.run(["docker", "compose", "logs", "--no-color", "--since", since, "sb-postgres"],
                       text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
    if p.returncode:
        raise RuntimeError("PostgreSQL log read failed")
    lines = p.stdout.splitlines()
    for index, line in enumerate(lines):
        if constraint not in line or "duplicate key value violates unique constraint" not in line:
            continue
        pid = re.search(r"\[(\d+)\]", line)
        if pid and any(f"[{pid[1]}]" in row and re.search(r"STATEMENT:\s+COMMIT\b", row)
                       for row in lines[index + 1:index + 12]):
            return dict(at_commit=True, category="unique_violation",
                        sqlstate="23505", sqlstate_observed="23505" in line)
    return dict(at_commit=False, category=None, sqlstate=None, sqlstate_observed=False)


def execute(args):
    api = connect(args, "deferred-commit", posts=4, workers=1)
    passed = True
    for repeat in (1, 2):
        api.check()
        with fixture(api) as f:
            table = f.verified_table()
            name = "lab_commit_" + uuid.uuid4().hex[:12]
            emit(kind="constraint_plan", table=f.table, constraint=name, repeat=repeat)
            prefix = "SET statement_timeout='4s'; SET lock_timeout='1s'; "
            try:
                sql(prefix + f'ALTER TABLE {table} ADD CONSTRAINT "{name}" UNIQUE ("sequence") DEFERRABLE INITIALLY DEFERRED;')
                exists = sql(f"SELECT condeferrable AND condeferred FROM pg_constraint WHERE conrelid='{table}'::regclass AND conname='{name}';").strip()
                if exists != "t":
                    raise RuntimeError("deferred constraint could not be verified")
                control = encode([reading(0), reading(1)])
                assert len(control) < 256
                positive = f.send(control)
                prior = f.rows([0, 1])
                emit(kind="positive_control", repeat=repeat, **positive, rows=prior)
                if positive["status"] != 200 or not prior["exact"]:
                    raise RuntimeError("deferred-constraint positive control failed")
                since = datetime.now(timezone.utc).isoformat()
                duplicate = encode([reading(2), reading(2)])
                assert len(duplicate) < 256
                response = f.send(duplicate)
                rows = f.rows([0, 1])
                db = db_evidence(since, name)
                status = response["status"]
                outcome = ("false_success" if status == 200 else "reported_error" if status == 500 else "unexpected_response")
                assertion = rows["exact"] and db["at_commit"] and (
                    outcome in ("false_success", "reported_error") if args.expect == "observe"
                    else outcome == args.expect)
                emit(kind="deferred_commit", repeat=repeat, attempted_sequences=[2, 2],
                     application_outcome=outcome, assertion=assertion, rows=rows, database=db, **response)
                passed &= assertion
                if not assertion:
                    return False
            finally:
                sql(prefix + f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "{name}";')
                remaining = sql(f"SELECT count(*) FROM pg_constraint WHERE conrelid='{table}'::regclass AND conname='{name}';").strip()
                emit(kind="constraint_cleanup", table=f.table, constraint=name, removed=remaining == "0")
                if remaining != "0":
                    raise RuntimeError("constraint cleanup not verified")
    api.check()
    return passed


p = parser(__doc__)
p.add_argument("--expect", choices=["observe", "false_success", "reported_error"], default="observe")
if __name__ == "__main__":
    raise SystemExit(cli(p, execute))
