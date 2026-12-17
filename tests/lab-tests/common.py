"""Safety and evidence helpers for the native SensBee test deployment."""
import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid
from urllib.parse import urlencode, urlsplit

TARGET = "http://127.0.0.1:18080"
COLUMNS = [
    dict(name=name, val_type=kind, val_unit=unit, val_ingest="LITERAL")
    for name, kind, unit in (("sequence", "INT", "number"),
                              ("temperature", "FLOAT", "celsius"),
                              ("humidity", "FLOAT", "percent"))
]
SQL = ["docker", "compose", "exec", "-T", "sb-postgres", "sh", "-c",
       'exec psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" "$POSTGRES_DB"']


def stamp():
    return datetime.now(timezone.utc).isoformat()


def emit(**fields):
    print(json.dumps(dict(at=stamp(), **fields)), flush=True)


def command(argv, data=None, timeout=5):
    p = subprocess.run(argv, input=data, text=True, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"{argv[0]} command exited {p.returncode}")
    return p.stdout


def sql(text):
    return command(SQL, text)


def parser(description):
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--target", choices=[TARGET], required=True)
    p.add_argument("--fixture-prefix", required=True,
                   help="3–16 lowercase alphanumeric/hyphen characters. Each sensor gets a random suffix.")
    return p


def available_ram():
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():   # Linux (the RHEL VM)
        return int(next(l.split()[1] for l in meminfo.read_text().splitlines()
                        if l.startswith("MemAvailable:"))) * 1024
    # macOS (Docker Desktop): free + inactive + purgeable pages from vm_stat
    out = command(["vm_stat"])
    page = int(re.search(r"page size of (\d+) bytes", out).group(1))
    pages = {k.strip(): int(v.strip().rstrip(".")) for k, v in (l.split(":", 1) for l in out.splitlines()[1:] if ":" in l)}
    return page * sum(pages.get(k, 0) for k in ("Pages free", "Pages inactive", "Pages purgeable"))


def guard():
    # Docker Desktop keeps its root dir inside its VM, so check it only when it exists on this host.
    paths = [str(Path.cwd()), command(["docker", "info", "--format", "{{.DockerRootDir}}"]).strip()]
    free = {p: shutil.disk_usage(p).free for p in paths if Path(p).exists()}
    memory = available_ram()
    emit(kind="resources", free_bytes=free, available_ram_bytes=memory)
    if min(free.values()) < 3 * 1024**3 or memory < 1024**3:
        raise RuntimeError("guest resource guard failed: requires 3 GiB disk and 1 GiB RAM")
    names = command(["docker", "compose", "ps", "-aq"]).split()
    if len(names) != 4:
        raise RuntimeError("expected four lab containers")
    snapshot = command(["docker", "inspect", "--format",
                        '{{index .Config.Labels \"com.docker.compose.service\"}} {{.State.Status}} {{.RestartCount}} {{.State.OOMKilled}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}',
                        *names]).splitlines()
    emit(kind="container_state", rows=sorted(snapshot))
    if any(line.split()[1] != "running" or line.split()[3] != "false" for line in snapshot):
        raise RuntimeError("container state guard failed")
    if not any(l.startswith("sb-postgres ") and l.endswith(" healthy") for l in snapshot):
        raise RuntimeError("PostgreSQL health guard failed")
    if not any(l.startswith("sb-sensbee ") for l in snapshot):
        raise RuntimeError("unexpected backend container")
    try:
        stats = command(["docker", "stats", "--no-stream", "--format",
                         "{{.Name}} {{.CPUPerc}} {{.MemUsage}}", *names])
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        emit(kind="container_resources", unavailable=type(exc).__name__)
    else:
        emit(kind="container_resources", samples=stats.splitlines())
    return sorted(snapshot)


def connect(args, case, posts, workers):
    if not re.fullmatch(r"[a-z][a-z0-9-]{2,15}", args.fixture_prefix):
        raise RuntimeError("invalid fixture prefix")
    emit(kind="plan", case=case, target=args.target, fixture_prefix=args.fixture_prefix,
         max_write_posts=posts, max_concurrent_clients=workers, max_case_seconds=60,
         max_fault_repeats=2, min_disk_gib=3, min_available_ram_gib=1)
    initial = guard()
    api = API(args.target)
    if api.json("/api/healthchecker")["status"] != "success":
        raise RuntimeError("API health guard failed")
    api.initial = initial
    api.prefix = args.fixture_prefix
    api.token = api.json("/auth/dev/login", method="POST")["jwt"]
    return api


class API:
    def __init__(self, target):
        self.host = urlsplit(target)

    def call(self, path, body=None, method=None, timeout=3, authenticated=False):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["Authorization"] = self.token
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(self.host.hostname, self.host.port, timeout=timeout)
        start = time.monotonic()
        try:
            conn.request(method or ("POST" if body is not None else "GET"), path, body, headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, data, round((time.monotonic() - start) * 1000, 2)
        finally:
            conn.close()

    def json(self, path, value=None, **kwargs):
        status, body, _ = self.call(path, encode(value) if value is not None else None, **kwargs)
        if not 200 <= status < 300:
            raise RuntimeError(f"fixture or read-back HTTP {status}")
        return json.loads(body) if body else None

    def check(self):
        if guard() != self.initial or self.json("/api/healthchecker")["status"] != "success":
            raise RuntimeError("deployment changed during test")


def reading(seq):
    return dict(sequence=seq, temperature=20 + seq % 12 / 2, humidity=40 + seq % 20 / 2)


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


@contextmanager
def fixture(api):
    name = f"{api.prefix}-{uuid.uuid4().hex[:12]}"
    sensor_id = str(uuid.UUID(api.json("/api/sensors/create", dict(
        name=name, permissions=[], columns=COLUMNS, storage=dict(variant="DEFAULT", params={})),
        authenticated=True)["uuid"]))
    path = f"/api/sensors/{sensor_id}"
    table = "s_" + sensor_id.replace("-", "")
    keys = {}
    emit(kind="fixture", name=name, sensor_id=sensor_id, derived_table=table)
    try:
        for op in ("READ", "WRITE"):
            keys[op] = api.json(path + "/api_key/create", dict(name=f"lab-{op}", operation=op),
                                authenticated=True)["id"]
        yield Fixture(api, path, table, keys)
    finally:
        failed = []
        for op, key in keys.items():
            try:
                api.json(path + f"/api_key/{key}/delete", authenticated=True, method="DELETE")
            except Exception as exc:
                failed.append((op, type(exc).__name__))
        emit(kind="cleanup", sensor_id=sensor_id, retained_sensor=True, key_revoke_failures=failed)
        if failed:
            raise RuntimeError("fixture key cleanup failed")


class Fixture:
    def __init__(self, api, path, table, keys):
        self.api, self.path, self.table, self.keys = api, path, table, keys

    def verified_table(self):
        count = sql(f"""SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                         JOIN pg_attribute a ON c.oid=a.attrelid
                         WHERE n.nspname='public' AND c.relname='{self.table}'
                         AND c.relkind='r' AND a.attname='sequence' AND a.atttypid='int4'::regtype;
                      """).strip()
        if count != "1":
            raise RuntimeError("fresh fixture table/column not verified")
        return f'public."{self.table}"'

    def send(self, body, timeout=3, **params):
        # Extra query parameters (e.g. ingest_id) are ignored by the official backend.
        path = self.path + "/data/ingest?" + urlencode({"key": self.keys["WRITE"], **params})
        start = time.monotonic()
        try:
            status, _, ms = self.api.call(path, body, timeout=timeout)
            return dict(status=status, request_ms=ms, content_length=len(body))
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            return dict(status=None, transport=type(exc).__name__, content_length=len(body),
                        request_ms=round((time.monotonic() - start) * 1000, 2))

    def rows(self, expected_sequences, max_rows=200):
        query = urlencode(dict(key=self.keys["READ"], limit=max_rows))
        got = self.api.json(self.path + "/data/load?" + query)
        actual = [dict((key, row[key]) for key in reading(0)) for row in got]
        counts = Counter(row["sequence"] for row in actual)
        expected = sorted(expected_sequences)
        return dict(values=actual, stored=len(actual), sequences=sorted(counts.elements()),
                    missing=sorted(set(expected) - counts.keys()),
                    unexpected=sorted(counts.keys() - set(expected)),
                    duplicates=sorted(seq for seq, n in counts.items() if n > 1),
                    exact=sorted(actual, key=lambda row: row["sequence"]) == [reading(n) for n in expected])


def cli(p, execute):
    args = p.parse_args()
    try:
        passed = execute(args)
    except Exception as exc:
        # Avoid exposing HTTP paths, credentials, SQL stderr or request URLs.
        message = str(exc) if type(exc) is RuntimeError else None
        emit(kind="harness_error", error=type(exc).__name__, message=message)
        return 2
    emit(kind="test_summary", passed=passed)
    return 0 if passed else 1
