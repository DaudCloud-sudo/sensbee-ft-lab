"""F12: Mosquitto broker failure : stop the broker for 10 s, start it again.

  mqtt-broker-restart   MQTT readings before the outage, during it (each one a separate publish attempt,
                        like a device that connects per reading) and after it, then again 30 s later.
                        Shows whether ingestion stops, whether SensBee resubscribes by itself, and whether
                        the HTTP health check notices anything.
"""
import json
import subprocess
import time

from common import cli, connect, emit, fixture, parser, reading

BROKER = "sb-service-mosquitto"


def compose(*args, timeout=60):
    p = subprocess.run(["docker", "compose", *args], capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"docker compose {args[0]} exited {p.returncode}")
    return p.stdout


def network():
    cid = compose("ps", "-q", BROKER).strip()
    out = subprocess.run(["docker", "inspect", "--format", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}", cid],
                         capture_output=True, text=True, check=True).stdout.split()
    return out[0]


def publish(f, net, seq):
    """One QoS 1 publish from a separate client container, as a device would. Returns True if the broker took it."""
    sensor_id = f.path.rsplit("/", 1)[1]
    p = subprocess.run(["docker", "run", "--rm", "--network", net, "eclipse-mosquitto:2.0", "mosquitto_pub",
                        "-V", "mqttv311", "-h", "mosquitto", "-p", "1883", "-q", "1",
                        "-t", f"/api/sensors/{sensor_id}/{f.keys['WRITE']}", "-m", json.dumps([reading(seq)])],
                       capture_output=True, text=True, timeout=30)
    return p.returncode == 0


def phase(f, net, name, seqs):
    accepted = [s for s in seqs if publish(f, net, s)]
    emit(kind="publish", phase=name, sent=len(seqs), accepted_by_broker=len(accepted))
    return accepted


def health(api):
    try:
        return api.call("/api/healthchecker", timeout=3)[0]
    except OSError as exc:
        return type(exc).__name__


def run(api, f):
    net = network()
    phases = {}
    phases["before"] = (list(range(0, 5)), phase(f, net, "before", list(range(0, 5))))
    time.sleep(3)
    compose("stop", "--timeout", "2", BROKER)
    t_down = time.monotonic()
    emit(kind="fault", action="stop", service=BROKER)
    phases["during"] = (list(range(100, 105)), phase(f, net, "during", list(range(100, 105))))
    time.sleep(max(0, 10 - (time.monotonic() - t_down)))
    compose("start", BROKER)
    emit(kind="fault", action="start", service=BROKER, down_s=round(time.monotonic() - t_down, 1))
    time.sleep(10)
    health_after = health(api)
    phases["after_10s"] = (list(range(200, 205)), phase(f, net, "after_10s", list(range(200, 205))))
    time.sleep(30)
    phases["after_40s"] = (list(range(300, 305)), phase(f, net, "after_40s", list(range(300, 305))))
    time.sleep(5)
    expected = [s for sent, _ in phases.values() for s in sent]
    got = f.rows(expected, max_rows=500)
    stored = {}
    for s in got["sequences"]:
        stored[s] = stored.get(s, 0) + 1
    summary = {name: dict(sent=len(sent), accepted_by_broker=len(acc), stored=sum(1 for s in sent if stored.get(s)),
                          duplicates=[s for s in sent if stored.get(s, 0) > 1])
               for name, (sent, acc) in phases.items()}
    logs = compose("logs", "--no-color", "--since", "2m", "sb-sensbee").splitlines()
    mqtt_lines = [l[-200:] for l in logs if "mqtt" in l.lower() or "MQTT" in l][-12:]
    emit(kind="broker_result", phases=summary, api_health_after_restart=health_after, backend_mqtt_log=mqtt_lines)
    # Requirement: once the broker is back, every reading it accepts is stored once (Q1, Q2, Q5 self-healing).
    return all(p["stored"] == p["accepted_by_broker"] and not p["duplicates"] for p in summary.values())


def main():
    p = parser(__doc__.splitlines()[0])
    p.add_argument("case", choices=["mqtt-broker-restart"])

    def execute(args):
        api = connect(args, args.case, 0, 1)
        with fixture(api) as f:
            f.verified_table()
            return run(api, f)

    raise SystemExit(cli(p, execute))


if __name__ == "__main__":
    main()
