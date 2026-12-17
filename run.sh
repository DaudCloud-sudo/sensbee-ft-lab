#!/usr/bin/env bash
# Runs one lab test case and stores its evidence in evidence/<case>-XXXXXXXX/.
# Usage: bash ./run.sh <case>   (bash ./run.sh with no case lists them)
set -euo pipefail
umask 077
cd "$(dirname "$(realpath "$0")")"
fail() { echo "run.sh: $*" >&2; exit 1; }

# Test IDs (F1..F13, PROOF) from tests/catalog.tsv: run each of the test's cases, exit 1 if any fails.
id=${1:-}; id=${id^^}
if [[ $id =~ ^(F[0-9]+|PROOF)$ ]]; then
    cases=$(awk -F'\t' -v id="$id" '$1 == id {print $2}' tests/catalog.tsv)
    [[ -n $cases ]] || fail "unknown test id $1 (see tests/catalog.tsv)"
    rc=0
    while read -r c; do bash "$0" $c || rc=1; done < <(tr ',' '\n' <<< "$cases")
    exit "$rc"
fi

# 1. This folder must be a set-up sensbee-ft-lab checkout.
[[ -f SENSBEE_PIN && -f compose.yaml ]] || fail "not a sensbee-ft-lab checkout"
[[ -f .env && -d source/.git ]] || fail "run scripts/setup.sh first"
pin=$(<SENSBEE_PIN)
[[ $(sed -n 's/^SENSBEE_PIN=//p' .env) == "$pin" ]] || fail ".env pins a different commit than SENSBEE_PIN"
[[ $(git -C source rev-parse HEAD) == "$pin" ]] || fail "source/ is not at the pinned commit; rerun scripts/setup.sh"
[[ -z $(git -C source status --porcelain) ]] || fail "source/ has local changes; tests must run on unmodified SensBee"

# 2. Docker must be the local daemon, and Compose must use this folder's settings only.
[[ -z ${DOCKER_HOST:-} && -z ${DOCKER_CONTEXT:-} ]] || fail "unset DOCKER_HOST/DOCKER_CONTEXT (local Docker only)"
[[ $(docker context inspect --format '{{.Endpoints.docker.Host}}') == unix://* ]] || fail "Docker must be a local daemon (unix socket)"
[[ -z ${COMPOSE_PROJECT_NAME:-}${COMPOSE_FILE:-} ]] || fail "unset COMPOSE_PROJECT_NAME/COMPOSE_FILE"
project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env)
[[ $project == sensbee-lab-* ]] || fail "COMPOSE_PROJECT_NAME in .env must start with sensbee-lab-"

# 3. The running stack must be this lab's: own DB volume, API on loopback only, image built from the pin.
pg=$(docker compose ps -q sb-postgres)
api=$(docker compose ps -q sb-sensbee)
[[ -n $pg && -n $api ]] || fail "lab is not running: docker compose up -d --build --wait"
[[ $(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$pg") == "${project}_lab-db" ]] || fail "database volume is not this lab's"
[[ $(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "${project}_lab-db") == "$project" ]] || fail "database volume belongs to another project"
[[ $(docker port "$api" 8080/tcp) == '127.0.0.1:18080' ]] || fail "API must be bound to 127.0.0.1:18080 only"
[[ $(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$api") == "$project" ]] || fail "API container belongs to another project"
image=$(docker inspect --format '{{.Image}}' "$api")
revision=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
# Variant: the official backend, or the lab prototype built by scripts/proto.sh from the pin plus patches/minimal-fix.patch.
if [[ $revision == "$pin" ]]; then
    variant=official
elif [[ $revision == "$pin+minimal-fix-$(sha256sum patches/minimal-fix.patch | cut -c1-12)" ]]; then
    variant=minimal-fix
elif [[ $revision == "$pin+cache_sync" ]]; then
    variant=official+cache_sync
else
    fail "backend image is neither the pin nor the current prototype patch; docker compose up -d --build --wait (or scripts/proto.sh on)"
fi
target=http://127.0.0.1:18080
record() {
    local name=$1 rc=0
    shift
    local output
    output=$(mktemp -d "evidence/${name}-XXXXXXXX")
    printf '%s\n' "$image" > "$output/image.txt"
    printf '%s\nbackend: %s\nworker: %s\n' "$variant" "$revision" "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' \
        "$(docker inspect --format '{{.Image}}' "$(docker compose ps -q sb-service-transform)")" 2>/dev/null)" > "$output/variant.txt"
    printf '%q ' "$@" > "$output/command.txt"
    printf '\n' >> "$output/command.txt"
    "$@" 2>"$output/stderr.txt" | tee "$output/result.jsonl" || rc=$?
    printf '%s\n' "$rc" > "$output/exit.txt"
    printf 'Exit %s. Evidence: %s\n' "$rc" "$PWD/$output"
    if [[ $name == known && $rc == 0 ]]; then
        printf '%s\n%s\n' "$api" "$pg" > evidence/known-pass
    fi
    return "$rc"
}
targeted() {
    local name=$1 script=$2
    shift 2
    record "$name" python3 -B "tests/lab-tests/$script" --target "$target" --fixture-prefix "lab-$name" "$@"
}
if [[ ${1:-} == known ]]; then
    targeted known first.py known
    exit
fi
[[ $(cat evidence/known-pass) == "$api"$'\n'"$pg" ]] || { echo 'Run the known-data case for these containers first.' >&2; exit 1; }
case ${1:-} in
    old-sizes) targeted old-sizes first.py old-sizes ;;
    boundary) targeted boundary test_payload_boundary.py --limit-bytes 262144 ;;
    concurrency) targeted concurrent test_ingest_pressure.py --mode normal ;;
    mqtt|transform) record "$1" python3 -B tests/verify-ingest-path.py "$1" ;;
    lock|lock-timeout) targeted "$1" test_ingest_pressure.py --mode "$1" ;;
    commit) targeted commit test_commit_error.py --expect reported_error ;;
    transform-check|transform-fault|transform-endless|transform-kill|transform-slow|transform-hang|transform-burst|transform-backend-kill|exactly-once|transform-memory)
        # Tests that stop, kill or pause a container always get an independent watchdog.
        case $1 in transform-fault|transform-kill|transform-hang|transform-burst) scripts/watchdog.sh 90 ;;
                   transform-backend-kill|exactly-once) scripts/watchdog.sh 300 ;; esac
        # Disarm when the test ends by itself, so a watchdog can never fire inside a later test.
        trap 'scripts/watchdog.sh cancel >/dev/null' EXIT
        record "$1" python3 -B tests/lab-tests/transform-check.py --target "$target" --fixture-prefix lab-transform "$1"
        ;;
    db-kill|db-mqtt-outage|db-pool-starvation|db-incremental-race)
        # PostgreSQL is killed in db-kill and db-mqtt-outage: the watchdog starts it again if the test is interrupted.
        case $1 in db-kill|db-mqtt-outage) scripts/watchdog.sh 120; trap 'scripts/watchdog.sh cancel >/dev/null' EXIT ;; esac
        name=$1; [[ ${2:-} == --retry ]] && name+=-retry; [[ ${2:-} == --prepared ]] && name+=-prepared
        record "$name" python3 -B tests/lab-tests/test_db_faults.py --target "$target" --fixture-prefix lab-db "$@"
        ;;
    mqtt-broker-restart)
        # The broker is stopped for 10 s; the watchdog only covers the worker, backend and DB, so restart it here too.
        trap 'docker compose start sb-service-mosquitto >/dev/null 2>&1' EXIT
        record "$1" python3 -B tests/lab-tests/test_mqtt_broker.py --target "$target" --fixture-prefix lab-mqtt "$1"
        ;;
    two-backends)
        # Starts a second backend (compose.multi.yaml) and removes it at the end, also if the test is interrupted.
        scripts/watchdog.sh 300; trap 'scripts/watchdog.sh cancel >/dev/null; docker compose -f compose.yaml -f compose.multi.yaml rm -sf sb-sensbee-2 >/dev/null 2>&1' EXIT
        record "$1" python3 -B tests/lab-tests/test_multi_backend.py --target "$target" --fixture-prefix lab-multi "$1"
        ;;
    load)
        [[ $# == 4 && $2 =~ ^(200|250|300)$ && $3 =~ ^(1|3)$ && $4 =~ ^(1|3|5)$ ]] ||
            { echo 'Usage: bash ./run.sh load RATE SENSORS READINGS_PER_POST'; exit 2; }
        [[ ! -e evidence/stop-rate ]]
        python3 -B -c 'import sys; sys.path.insert(0, "tests/lab-tests"); from common import guard; guard()'
        record "load-$2-$3-$4" env SENSBEE_LOAD_STOP="$PWD/evidence/stop-rate" python3 -B tests/load-ramp.py --rates "$2" --seconds 20 --sensors "$3" --workers 32 --batch "$4"
        ;;
    rate)
        [[ ! -e evidence/stop-rate ]]
        python3 -B -c 'import sys; sys.path.insert(0, "tests/lab-tests"); from common import guard; guard()'
        record rate env SENSBEE_LOAD_STOP="$PWD/evidence/stop-rate" python3 -B tests/load-ramp.py --rates 150 --seconds 20 --sensors 3 --workers 24 --batch 1
        ;;
    *) echo 'Choose a test id F1..F13 or PROOF (tests/catalog.tsv), or a case: known, old-sizes, boundary, concurrency, mqtt, transform, lock, lock-timeout, commit, transform-check, transform-fault, transform-endless, transform-kill, transform-slow, transform-hang, transform-burst, transform-backend-kill, exactly-once, transform-memory, db-kill [--retry], db-mqtt-outage, db-pool-starvation, db-incremental-race [--prepared], mqtt-broker-restart, two-backends, load RATE SENSORS READINGS, rate.' >&2; exit 2 ;;
esac
