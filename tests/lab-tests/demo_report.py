"""Plain-English view of the lab tests, for live demos (used by demo.sh).

  live F2         read run.sh output on stdin, show progress, then the result card
  show F2 DIR     print the result card for a saved evidence folder
  table F1 DIR1 F2 DIR2 ...   one-line-per-test summary

It only reads text and evidence files; it never touches the lab.
"""
import json
import os
import re
import select
import sys
import time

TTY = sys.stdout.isatty()


def c(code, text):
    return f"\033[{code}m{text}\033[0m" if TTY else text


RED, GREEN, YELLOW, BOLD, DIM, CYAN = (lambda t: c("1;31", t), lambda t: c("1;32", t), lambda t: c("1;33", t),
                                     lambda t: c("1", t), lambda t: c("2", t), lambda t: c("36", t))

CATALOG = {}
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "catalog.tsv"), encoding="utf-8") as _f:
    for _line in _f:
        if _line.strip() and not _line.startswith("#"):
            _id, _cases, _title = _line.rstrip("\n").split("\t")
            CATALOG[_id] = {"cases": _cases, "title": _title}

# --- what each test does (titles and run.sh cases: tests/catalog.tsv) ---
TESTS = {
    "F1": dict(does=["Sends normal readings: they work.",
                     "Sends one reading and KILLS the Node.js worker while it is converting it.",
                     "Checks: did the sender get an answer? Is the reading in the database?"],
               must="The sender gets a clear error quickly, and a resend is saved exactly once.",
               fix="Rust gives up after 5 s and answers 'not saved'; nginx sends the next try to another Node.js worker."),
    "F2": dict(does=["FREEZES the Node.js worker (docker pause): the process exists but answers nothing.",
                     "Sends a reading, waits 15 s, then RESENDS it like a real sensor would.",
                     "Unfreezes Node.js and counts how often the reading is in the database."],
               must="No endless waiting, and the reading saved once, never twice.",
               fix="5 s limit in Rust + receipt number (ingest_id): the database refuses the second copy."),
    "F3": dict(does=["STOPS the Node.js worker.",
                     "Sends 130 readings at once, then starts Node.js again.",
                     "Compares what each sender was told with what is in the database."],
               must="Every sender hears the truth: 'saved' or 'not saved'.",
               fix="Readings wait safely in the PostgreSQL inbox; the sender hears 202 'accepted' and the reading is saved later, once."),
    "F4": dict(does=["Gives one sensor a script that allocates more than 128 MB.",
                     "Sends one reading (it should fail), then 3 normal readings for the SAME sensor.",
                     "Checks another sensor too."],
               must="Only the bad reading fails; the sensor's next readings work again.",
               fix="Node.js throws away the broken script sandbox and builds a fresh one (small fix, already in the prototype)."),
    "F5": dict(does=["Sends readings whose script never ends (while(true)).",
                     "Sends a normal reading for another sensor at the same time.",
                     "Then: a script that takes 0.9 s per reading, 5 readings in a row."],
               must="The endless script is stopped; other sensors are not affected.",
               fix="Already works today (1 s limit in Node.js). Kept as-is."),
    "F6": dict(does=["Each reading takes 0.9 s to convert.",
                     "KILLS the Rust backend at a chosen moment: before, around and after the database save.",
                     "Restarts it and resends anything that did not get 'OK'."],
               must="Nothing lost, nothing saved twice.",
               fix="Already safe today; with nginx + 2 backends the other backend keeps serving meanwhile."),
    "F7": dict(does=["Sends 200 readings in a row.",
                     "KILLS PostgreSQL in the middle, starts it again after ~5 s.",
                     "Every sender that got an error RESENDS."],
               must="Every reading saved exactly once.",
               fix="Receipt number: the resend of an already-saved reading is recognised and not saved again."),
    "F8": dict(does=["100 parallel readings, each adds +1 to a running total.",
                     "Every request gets 'OK'.",
                     "Reads the final total from the database."],
               must="Total = 100.",
               fix="Database migration: the total is computed inside one locked database step, not read-then-write."),
    "F9": dict(does=["Sends 200 readings in a row.",
                     "KILLS PostgreSQL in the middle (no resend this time).",
                     "Counts how many readings could not be saved while it was down."],
               must="Another database takes over by itself; writing continues.",
               fix="3 PostgreSQL + Patroni. Patroni trial: 0 of 2,201 writes lost, 20 s pause, no human needed."),
    "F10": dict(does=["Opens 0, 10, 18, then 20 live dashboards (websockets).",
                      "Each time, sends one new reading and checks the health page."],
                must="New readings are still saved; if not, the health page must say so.",
                fix="Dashboards get their own small connection pool; the health check really tests the database."),
    "F11": dict(does=["Sends 5 MQTT readings (database up).",
                      "Stops PostgreSQL, sends 20 MQTT readings.",
                      "Starts PostgreSQL, sends 5 more, counts what is saved."],
                must="All 30 saved (late is fine, lost is not).",
                fix="MQTT QoS 1: Rust says 'got it' to the broker only after the reading is in the database inbox."),
    "F12": dict(does=["Sends 5 MQTT readings: normal.",
                      "Stops Mosquitto for 10 s, sends 5.",
                      "Starts it again, sends 5 after 10 s and 5 after 40 s."],
                must="After the broker is back, readings are saved again.",
                fix="Rust subscribes again after every reconnect; persistent session + QoS 1 keeps waiting messages."),
    "F13": dict(does=["Starts backend B next to backend A.",
                      "Logs in on A and uses the login on B; deletes a key on A and tries it on B.",
                      "Kills A and sends to B; sends MQTT readings with both running."],
                must="Both backends behave like one system.",
                fix="Fixed cache sync + logins stored in the database + own MQTT name per backend with a shared subscription."),
    "PROOF": dict(does=["A: Node.js killed (1 reading)   B: Node.js frozen (4)",
                        "C: Node.js stopped during a burst (30)   D: Rust killed (5)",
                        "Every sender resends until it hears 'OK'. Then: count each reading in the database."],
                  must="40 of 40 saved exactly once.",
                  fix="Today: fails. With the fix prototype (scripts/proto.sh on): passes."),
}


def status_word(s):
    if s is None or s == "None" or s == "TimeoutError":
        return "NO ANSWER"
    return {200: "200 OK", 202: "202 accepted", 401: "401 refused", 500: "500 error"}.get(s, str(s))


def lst(x, n=8):
    x = list(x or [])
    return "none" if not x else (", ".join(map(str, x[:n])) + (f" … ({len(x)} in total)" if len(x) > n else ""))


# --- per-test interpretation: returns list of (ok, text); ok = True / False / None (neutral) --------
def interpret(test, ev):
    o = lambda kind: next((e for e in reversed(ev) if e.get("kind") == kind), {})
    L = []
    if test == "F1":
        r = o("kill_outcome")
        L.append((r.get("inflight_status") is not None, f"Answer to the sender of the in-flight reading: {status_word(r.get('inflight_status'))}"))
        L.append((None, f"In-flight reading in the database: {'yes' if r.get('inflight_row_stored') else 'NO, it is lost'}"))
        L.append((r.get("recovered_sequence") is not None, f"After Node.js came back, new readings work again: {'yes' if r.get('recovered_sequence') is not None else 'no'}"))
    elif test == "F2":
        r = o("hang_outcome")
        L.append((r.get("hung_status") is not None, f"First try: {status_word(r.get('hung_status'))} after {r.get('hung_ms', 0) / 1000:.1f} s"))
        L.append((r.get("retry_status") is not None, f"Resend: {status_word(r.get('retry_status'))}"))
        L.append((r.get("api_health_during_hang") != 200 or None, f"Health page during the freeze: {r.get('api_health_during_hang')} (says 'all OK' while nothing is saved)"))
        n = r.get("rows_for_hung_reading")
        L.append((n is not None and n <= 1, f"Copies of that reading in the database: {n}" + ("  <-- SAVED TWICE" if n and n > 1 else "")))
    elif test == "F3":
        r = o("burst_outcome")
        st = r.get("client_statuses", {})
        L.append((None, "What the 130 senders were told: " + ", ".join(f"{status_word(k)} {v} times" for k, v in st.items())))
        L.append((None, f"Readings in the database afterwards: {r.get('stored_of_burst')} of {r.get('burst')}"))
        fbs = r.get("failed_but_stored", 0)
        fbs = len(fbs) if isinstance(fbs, list) else fbs
        L.append((fbs == 0, f"Told 'failed' but actually saved: {fbs}  (each resend of these would be a duplicate)"))
        L.append((None, f"Health page during the outage: {r.get('api_health_during')}"))
    elif test == "F4":
        r = o("memory_outcome")
        same = r.get("same_script_after", [])
        L.append((None, f"The memory-hungry reading: {status_word(r.get('hog_status'))} (expected)"))
        L.append((all(s == 200 for s in same) and bool(same), f"Same sensor, 3 normal readings afterwards: {', '.join(status_word(s) for s in same)}"))
        L.append((all(s == 200 for s in r.get("other_sensor", [])), f"Another sensor: {', '.join(status_word(s) for s in r.get('other_sensor', []))}"))
    elif test == "F5":
        r = o("endless_outcome")
        if r:
            L.append((all(s == 500 for s in r.get("spin_statuses", [])), f"Endless-loop readings: {', '.join(status_word(s) for s in r.get('spin_statuses', []))} (stopped after ~1 s)"))
            L.append((r.get("normal_during_status") == 200, f"Other sensor at the same time: {status_word(r.get('normal_during_status'))}"))
            L.append((not r.get("spin_rows_stored"), f"Endless readings saved: {len(r.get('spin_rows_stored') or [])} (correct: 0)"))
        r = o("slow_outcome")
        if r:
            lat = r.get("a_latency_ms_sorted", [])
            L.append((None, f"Slow script, 5 readings: answered after {', '.join(f'{x / 1000:.1f}' for x in lat)} s (they queue one after another)"))
            L.append((r.get("b_status") == 200, f"Other sensor meanwhile: {status_word(r.get('b_status'))} in {r.get('b_latency_ms', 0):.0f} ms (not affected)"))
    elif test == "F6":
        r = o("backend_kill_outcome")
        cats = r.get("categories", {})
        L.append((None, "Kill moments: " + ", ".join(f"{v}x {k.replace('F8-not-committed', 'killed before save').replace('F9-committed-no-reply', 'saved, no reply').replace('committed-no-reply', 'saved, no reply').replace('not-committed', 'killed before save').replace('answered-200', 'already answered OK')}" for k, v in cats.items())))
        L.append((not r.get("missing"), f"Readings lost: {lst(r.get('missing'))}"))
        L.append((not r.get("duplicates"), f"Readings saved twice: {lst(r.get('duplicates'))}"))
    elif test in ("F7", "F9"):
        r = o("db_kill_result")
        st = r.get("attempt_statuses", {})
        L.append((None, f"{r.get('readings')} readings; PostgreSQL down for ~{(r.get('started_at_s', 0) - r.get('killed_at_s', 0)):.0f} s"))
        L.append((None, "Answers: " + ", ".join(f"{status_word(int(k) if k.isdigit() else k)} {v} times" for k, v in st.items())))
        if test == "F9":
            ns = r.get("never_stored", [])
            L.append((not ns, f"Readings NOT saved while the only database was down: {len(ns)}  (writing simply stops; nobody takes over)"))
            L.append((not r.get("acked_but_lost"), f"Readings told 'OK' but lost: {len(r.get('acked_but_lost') or [])}"))
        else:
            L.append((None, f"Readings resent by their sender: {r.get('retried_readings')}"))
            L.append((not r.get("acked_but_lost"), f"Told 'OK' but lost: {lst(r.get('acked_but_lost'))}"))
            L.append((not r.get("duplicates"), f"Saved twice: {lst(r.get('duplicates'))}" + ("  <-- the database saved it, but the sender never heard 'OK', so it resent" if r.get("duplicates") else "")))
    elif test == "F8":
        r = o("incremental_result")
        L.append((None, f"Requests answered 'OK': {r.get('http_200')} of {r.get('posts')}"))
        ok = r.get("latest_total") == r.get("expected_total")
        L.append((ok, f"Final total: {r.get('latest_total')}  (correct: {r.get('expected_total')})" + ("" if ok else "  <-- WRONG DATA, no error anywhere")))
    elif test == "F10":
        for s in [e for e in ev if e.get("kind") == "pool_step"]:
            good = s.get("ingest_status") == 200
            L.append((good if not good else None, f"{s.get('websockets_open'):>2} dashboards open -> new reading: {status_word(s.get('ingest_status'))} in {s.get('ingest_ms', 0) / 1000:.1f} s, health page: {s.get('health_status')}"))
        if L and L[-1][0] is False:
            L.append((False, "Saving is blocked, but the health page still says 'all OK'"))
    elif test == "F11":
        ph = o("db_mqtt_result").get("phases", {})
        for name, label in (("before", "database up"), ("during", "database DOWN"), ("after", "database back")):
            p = ph.get(name, {})
            L.append((p.get("stored") == p.get("sent"), f"{label:<14}: sent {p.get('sent')}, saved {p.get('stored')}"))
        lost = ph.get("during", {}).get("sent", 0) - ph.get("during", {}).get("stored", 0)
        if lost:
            L.append((False, f"{lost} MQTT readings disappeared without any error (QoS 0: the broker forgets them)"))
    elif test == "F12":
        ph = o("broker_result").get("phases", {})
        for name, label in (("before", "before restart"), ("during", "broker DOWN"), ("after_10s", "10 s after"), ("after_40s", "40 s after")):
            p = ph.get(name, {})
            ok = None if name == "during" else p.get("stored") == p.get("sent")
            L.append((ok, f"{label:<15}: sent {p.get('sent')}, broker accepted {p.get('accepted_by_broker')}, SensBee saved {p.get('stored')}"))
        L.append((None, "The broker is back and accepts messages, but SensBee never subscribes again -> nothing saved"
                  if ph.get("after_40s", {}).get("stored") == 0 else "SensBee saves again after the restart"))
    elif test == "F13":
        r = o("multi_result")
        L.append((r.get("token_from_a_on_b") == 200, f"Login made on A, used on B: {status_word(r.get('token_from_a_on_b'))}" + ("  (logins live only in A's memory)" if r.get("token_from_a_on_b") == 401 else "")))
        L.append((r.get("revoked_key_on_b") == 401, f"Key deleted on A, then used on B: {status_word(r.get('revoked_key_on_b'))}" + ("  <-- DELETED KEY STILL WORKS" if r.get("revoked_key_on_b") == 200 else "")))
        L.append((r.get("ingest_b_while_a_dead") == 200, f"A killed, reading sent to B: {status_word(r.get('ingest_b_while_a_dead'))}"))
        L.append((not r.get("broker_client_takeovers"), f"MQTT: A and B kicked each other off the broker {r.get('broker_client_takeovers')} times (same client name)"))
        L.append((bool(r.get("mqtt_stored")), f"MQTT readings saved while both run: {r.get('mqtt_stored')}"))
    elif test == "PROOF":
        for p in [e for e in ev if e.get("kind") == "phase_outcome"]:
            L.append((p.get("duplicates") == 0 and p.get("missing") == 0,
                      f"Phase {p.get('phase')}: {p.get('readings'):>2} readings -> once {p.get('stored_once')}, twice {p.get('duplicates')}, lost {p.get('missing')}, longest wait {p.get('longest_wait_ms', 0) / 1000:.1f} s"))
        r = o("exactly_once_outcome")
        d = r.get("duplicates", [])
        L.append((not d and not r.get("missing"), f"TOTAL: {r.get('readings', 0) - len(d) - len(r.get('missing', []))} of {r.get('readings')} saved exactly once; saved twice: {len(d)}; lost: {len(r.get('missing', []))}"))
    return L


def load(folder):
    ev = []
    with open(os.path.join(folder, "result.jsonl"), encoding="utf-8") as f:
        for line in f:
            try:
                ev.append(json.loads(line))
            except ValueError:
                pass
    return ev


def variant(folder):
    try:
        v = open(os.path.join(folder, "variant.txt"), encoding="utf-8").readline().strip()
    except OSError:
        v = "?"
    return {"official": "official SensBee", "minimal-fix": "FIX PROTOTYPE", "official+cache_sync": "official SensBee + cache sync"}.get(v, "older run, build not recorded" if v == "?" else v)


def passed(ev):
    s = next((e for e in reversed(ev) if e.get("kind") == "test_summary"), None)
    return None if s is None else bool(s.get("passed"))


def card(test, folders):
    t = TESTS[test]
    bar = "=" * 78
    print("\n" + BOLD(bar))
    print(BOLD(f" {test}  {CATALOG[test]['title']}"))
    print(DIM(f"     bash ./run.sh {test}   (runs: {CATALOG[test]['cases'].replace(',', ', ')})"))
    print(BOLD(bar))
    print(CYAN(" What the test does:"))
    for i, d in enumerate(t["does"], 1):
        print(f"   {i}. {d}")
    print(CYAN(" A fault-tolerant system must: ") + t["must"])
    results, ev_all = [], []
    for folder in folders:
        ev = load(folder)
        ev_all += ev
        results.append(passed(ev))
    print(CYAN(" What happened") + DIM(f"  (on {variant(folders[0])}):"))
    for ok, text in interpret(test, ev_all):
        mark = GREEN("  ok ") if ok is True else RED(" BAD ") if ok is False else "   - "
        print(f" {mark} {text}")
    ok = all(r is True for r in results)
    verdict = GREEN(" RESULT: HANDLED - the system survives this fault") if ok else RED(" RESULT: FAILED - the system breaks under this fault")
    print(verdict)
    print(YELLOW(" Redesign: ") + t["fix"])
    print(DIM(" Evidence: " + "  ".join(folders)))
    return ok


def live(test):
    """Show progress lines while run.sh runs; at its 'Exit N. Evidence: DIR' line, print the card."""
    names = {"sb-postgres": "PostgreSQL", "sb-service-mosquitto": "Mosquitto", "sb-sensbee": "Rust backend", "sb-service-transform": "Node.js worker"}
    acts = {"kill": "KILLED", "pause": "FROZEN", "unpause": "unfrozen", "stop": "STOPPED", "start": "started again", "restart": "restarted"}
    t0, last, folders = time.time(), time.time(), []
    while True:
        r, _, _ = select.select([sys.stdin], [], [], 10)
        if not r:
            print(DIM(f"   ... still running ({time.time() - t0:.0f} s)"), flush=True)
            continue
        line = sys.stdin.readline()
        if not line:
            break
        m = re.match(r"Exit (\d+)\. Evidence: (\S+)", line)
        if m:
            folders.append(m.group(2))
            continue
        try:
            e = json.loads(line)
        except ValueError:
            print(line.rstrip(), flush=True)
            continue
        k, msg = e.get("kind"), None
        if k == "plan":
            msg = f"start: {e.get('case')}"
        elif k == "phase":
            msg = f"phase {e.get('name')}"
        elif k == "worker_lifecycle":
            msg = f"Node.js worker {acts.get(e.get('action'), e.get('action'))}"
        elif k == "fault":
            msg = f"{names.get(e.get('service'), e.get('service'))} {acts.get(e.get('action'), e.get('action'))}"
        elif k == "backend_restarted":
            msg = f"Rust backend restarted (healthy after {e.get('healthy_after_ms', 0) / 1000:.1f} s)"
        elif k == "kill_trial":
            msg = f"Rust killed at {e.get('kill_at_ms')} ms -> first answer {status_word(e.get('first_status'))}, copies after resend: {e.get('rows_after_retry')}"
        elif k == "publish":
            msg = f"MQTT {e.get('phase')}: sent {e.get('sent')}, broker accepted {e.get('accepted_by_broker')}"
        elif k == "pool_step":
            msg = f"{e.get('websockets_open')} dashboards open -> new reading {status_word(e.get('ingest_status'))}"
        elif k in ("backend_b", "backend_a_restarted"):
            msg = f"{'second backend B up' if k == 'backend_b' else 'backend A restarted'}"
        elif k == "harness_error":
            msg = YELLOW(f"lab problem: {e}")
        if msg:
            print(f"   [{time.time() - t0:5.1f} s] {msg}", flush=True)
            last = time.time()
    if not folders:
        print(RED(" The test did not finish (see the messages above). Nothing to report."))
        return 2
    return 0 if card(test, folders) else 1


def table(pairs):
    print("\n" + BOLD(f" {'Test':<6}{'What we broke':<58}Result"))
    print(" " + "-" * 76)
    for test, folders in pairs:
        if not folders:
            print(f" {test:<6}{CATALOG[test]['title'][:56]:<58}{DIM('not run yet')}")
            continue
        ok = all(passed(load(f)) for f in folders)
        print(f" {test:<6}{CATALOG[test]['title'][:56]:<58}{GREEN('HANDLED') if ok else RED('FAILED')}  {DIM(variant(folders[0]))}")


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "live":
        sys.exit(live(sys.argv[2]))
    elif mode == "show":
        sys.exit(0 if card(sys.argv[2], sys.argv[3:]) else 1)
    elif mode == "table":
        args = sys.argv[2:]
        pairs, cur = [], None
        for a in args:
            if a in TESTS:
                cur = (a, [])
                pairs.append(cur)
            else:
                cur[1].append(a)
        table(pairs)
