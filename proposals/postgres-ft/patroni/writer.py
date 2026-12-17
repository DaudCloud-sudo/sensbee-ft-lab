"""Steady writer for the Patroni trial: one reading per 1/RATE s through HAProxy, retried with the same id until
acknowledged (INSERT ... ON CONFLICT DO NOTHING). Prints one JSON line per acknowledged reading and per error."""
import json, sys, time
import psycopg2

RATE, SECONDS = float(sys.argv[1]), float(sys.argv[2])
DSN = "host=haproxy port=5000 dbname=postgres user=postgres password=lab-only-superuser connect_timeout=2 " \
      "keepalives=1 keepalives_idle=1 keepalives_interval=1 keepalives_count=2 options='-c statement_timeout=3000'"
t0 = time.time()
out = lambda **kw: print(json.dumps(dict(t=round(time.time() - t0, 3), **kw)), flush=True)
conn = None
def db():
    global conn
    if conn is None or conn.closed:
        conn = psycopg2.connect(DSN)
        conn.autocommit = False
        with conn.cursor() as c:
            c.execute("SELECT inet_server_addr()::text, pg_is_in_recovery()")
            out(kind="connected", server=c.fetchone())
    return conn
while True:
    try:
        with db().cursor() as c:
            c.execute("CREATE TABLE IF NOT EXISTS readings (id int PRIMARY KEY, written_at timestamptz DEFAULT now())")
        conn.commit(); break
    except Exception as e:
        out(kind="error", id=None, error=type(e).__name__); conn = None; time.sleep(0.5)
seq = 0
while time.time() - t0 < SECONDS:
    time.sleep(max(0, t0 + seq / RATE - time.time()))
    first = time.time()
    while True:
        try:
            with db().cursor() as c:
                c.execute("INSERT INTO readings (id) VALUES (%s) ON CONFLICT DO NOTHING", (seq,))
            conn.commit()
            out(kind="ack", id=seq, waited_ms=round((time.time() - first) * 1000))
            break
        except Exception as e:
            out(kind="error", id=seq, error=type(e).__name__, msg=str(e).strip().splitlines()[0][:120] if str(e) else "")
            try: conn.close()
            except Exception: pass
            conn = None
            time.sleep(0.2)
    seq += 1
out(kind="done", sent=seq)
