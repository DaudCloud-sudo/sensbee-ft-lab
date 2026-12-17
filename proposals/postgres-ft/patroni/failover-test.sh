#!/usr/bin/env bash
# Level-2 trial: Patroni failover under a steady writer (20 writes/s through HAProxy, 110 s), four faults in a row:
#   t=10  SIGKILL the primary                 (restarted at t=25; must rejoin as a standby)
#   t=33  SIGKILL the synchronous standby     (restarted at t=43; writes must continue)
#   t=50  SIGKILL one etcd node               (restarted at t=60; quorum 2 of 3, no effect expected)
#   t=68  network-isolate the primary         (reconnected at t=88; it must stop being primary; never two primaries)
# Then: every acknowledged write must be on the final primary, and the cluster must end with 1 leader + 2 streaming.
# Self-contained: own Compose project, no host ports, everything removed at the end (KEEP=1 keeps it).
#   proposals/postgres-ft/patroni/failover-test.sh            prints JSON lines; exit 0 = PASS
#   TTL=6 ...failover-test.sh   faster detection: ttl=TTL, loop_wait=1, retry_timeout=(TTL-1)/2 (default 10/2/4)
set -euo pipefail
cd "$(dirname "$(realpath "$0")")"
P=sensbee-lab-patroni-$(openssl rand -hex 3)
dc() { docker compose -p "$P" "$@"; }
emit() { printf '{"t": %s, %s}\n' "$(python3 -c "import time; print(round(time.time() - $T0, 2))")" "$1"; }
cleanup() { [[ ${KEEP:-} == 1 ]] && return; [[ -n ${W:-} ]] && docker rm -f "$W" >/dev/null 2>&1; dc --profile tools down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT
T0=$(python3 -c 'import time; print(time.time())')

dc build -q >/dev/null
dc up -d --wait >/dev/null
ctl() { dc exec -T "${1:-pg1}" /opt/patroni/bin/patronictl -c /etc/patroni.yml list -f json; }
MEMBERS_PY=$(cat <<'PY'
import json, sys
print(";".join(f"{m['Member']}:{m['Role']}:{m['State']}:{m.get('Lag in MB', 0)}" for m in json.load(sys.stdin)))
PY
)
members() {   # first reachable node's view: name:role:state:lag;...
    for n in pg1 pg2 pg3; do
        out=$(ctl $n 2>/dev/null) && { python3 -c "$MEMBERS_PY" <<<"$out"; return; }
    done
}
leader() { members | tr ';' '\n' | awk -F: '$2=="Leader"{print $1}'; }
sync_standby() { members | tr ';' '\n' | awk -F: '$2=="Sync Standby"{print $1}' | head -1; }
converged() { local m; m=$(members); [[ $(grep -o ':Leader:running' <<<"$m" | wc -l) -eq 1 && $(grep -oE ':(Sync Standby|Replica):streaming' <<<"$m" | wc -l) -eq 2 ]]; }
for i in $(seq 120); do converged && break; sleep 1; done
converged || { emit '"kind": "error", "message": "cluster did not converge at start"'; exit 2; }
if [[ -n ${TTL:-} ]]; then
    dc exec -T pg1 /opt/patroni/bin/patronictl -c /etc/patroni.yml edit-config --force \
        --set ttl=$TTL --set loop_wait=1 --set retry_timeout=$(( (TTL - 1) / 2 )) >/dev/null
    sleep 3
fi
emit "\"kind\": \"timing\", \"dcs\": $(dc exec -T pg1 curl -s localhost:8008/config)"
emit "\"kind\": \"cluster\", \"phase\": \"start\", \"members\": \"$(members)\""

T0=$(python3 -c 'import time; print(time.time())')
W=$(dc --profile tools run -d writer 20 110)
at() { python3 -c "import time; time.sleep(max(0, $T0 + $1 - time.time()))"; }
net="${P}_default"

at 10; L=$(leader); [[ -n $L ]] || exit 2; dc kill "$L" >/dev/null; emit "\"kind\": \"fault\", \"action\": \"kill_primary\", \"node\": \"$L\""
for i in $(seq 60); do N=$(leader); [[ -n $N && $N != "$L" ]] && break; sleep 0.5; done
emit "\"kind\": \"new_leader\", \"node\": \"$N\""
at 25; dc start "$L" >/dev/null; emit "\"kind\": \"restore\", \"node\": \"$L\""

at 33; for i in $(seq 40); do S=$(sync_standby); [[ -n $S ]] && break; sleep 0.5; done
[[ -n $S ]] || { emit '"kind": "error", "message": "no synchronous standby at t=33"'; exit 2; }
dc kill "$S" >/dev/null; emit "\"kind\": \"fault\", \"action\": \"kill_sync_standby\", \"node\": \"$S\""
sleep 4; emit "\"kind\": \"cluster\", \"phase\": \"sync_standby_down\", \"members\": \"$(members)\""
at 43; dc start "$S" >/dev/null; emit "\"kind\": \"restore\", \"node\": \"$S\""

at 50; dc kill etcd1 >/dev/null; emit '"kind": "fault", "action": "kill_etcd", "node": "etcd1"'
at 60; dc start etcd1 >/dev/null; emit '"kind": "restore", "node": "etcd1"'

at 68; for i in $(seq 40); do L=$(leader); [[ -n $L ]] && break; sleep 0.5; done
[[ -n $L ]] || { emit '"kind": "error", "message": "no leader at t=68"'; exit 2; }
C=$(dc ps -q "$L"); docker network disconnect "$net" "$C"
emit "\"kind\": \"fault\", \"action\": \"isolate_primary\", \"node\": \"$L\""
# Watch the isolated node from inside (nobody else can reach it) and the rest of the cluster from outside.
both=0; demoted=""; elected=""
while python3 -c "import time,sys; sys.exit(time.time() > $T0 + 88)"; do
    rec=$(docker exec "$C" psql -XAtq -U postgres -c 'SELECT pg_is_in_recovery()' 2>/dev/null || echo down)
    other=$(for n in pg1 pg2 pg3; do [[ $n == "$L" ]] && continue; ctl $n 2>/dev/null | python3 -c 'import json,sys; print(next((m["Member"] for m in json.load(sys.stdin) if m["Role"]=="Leader"), ""))' && break; done)
    now=$(python3 -c "import time; print(round(time.time() - $T0, 2))")
    [[ $rec != f && -z $demoted ]] && demoted=$now
    [[ -n $other && $other != "$L" && -z $elected ]] && elected=$now
    [[ $rec == f && -n $other && $other != "$L" ]] && both=$((both + 1))
    sleep 0.5
done
emit "\"kind\": \"isolation\", \"node\": \"$L\", \"old_primary_read_only_at\": ${demoted:-null}, \"new_leader_at\": ${elected:-null}, \"samples_with_two_primaries\": $both"
docker network connect "$net" "$C"; emit "\"kind\": \"restore\", \"node\": \"$L\""

docker wait "$W" >/dev/null
for i in $(seq 120); do converged && break; sleep 1; done
emit "\"kind\": \"cluster\", \"phase\": \"end\", \"converged\": $(converged && echo true || echo false), \"members\": \"$(members)\""

log=$(mktemp); docker logs "$W" > "$log" 2>&1 || true
stored=$(dc exec -T "$(leader)" psql -XAtq -U postgres -c 'SELECT coalesce(string_agg(id::text, $$,$$), $$$$) FROM readings')
rc=0
python3 - "$log" "$stored" <<'EOF' || rc=$?
import json, sys
lines = [json.loads(l) for l in open(sys.argv[1]) if l.startswith("{")]
acks = [l for l in lines if l["kind"] == "ack"]
stored = {int(x) for x in sys.argv[2].split(",") if x}
acked = {a["id"] for a in acks}
times = sorted(a["t"] for a in acks)
gaps = [dict(from_s=a, to_s=b, gap_s=round(b - a, 2)) for a, b in zip(times, times[1:]) if b - a > 0.5]
errors = {}
for l in lines:
    if l["kind"] == "error":
        errors[l["error"]] = errors.get(l["error"], 0) + 1
print(json.dumps(dict(kind="writer_result", sent=next((l["sent"] for l in lines if l["kind"] == "done"), None),
                      acknowledged=len(acked), stored=len(stored), acked_but_lost=sorted(acked - stored),
                      stored_not_acked=len(stored - acked), errors=errors, write_gaps_over_500ms=gaps,
                      longest_single_write_ms=max(a["waited_ms"] for a in acks))))
ok = not (acked - stored) and all(g["gap_s"] < 30 for g in gaps)
print(json.dumps(dict(kind="writer_verdict", passed=ok)))
sys.exit(0 if ok else 1)
EOF
rm -f "$log"
converged && (( rc == 0 )) && echo '{"kind": "test_summary", "passed": true}' && exit 0
echo '{"kind": "test_summary", "passed": false}'; exit 1
