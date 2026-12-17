#!/usr/bin/env bash
# Verifies migration 20261215120000_fault_tolerance on a throwaway postgres:17-alpine container (no lab, no SensBee).
# Shows each bug on the official schema first, then the behaviour after the migration, then down and up again.
#   proposals/postgres-ft/tests/test-migration.sh [source/migrations] [proposals/postgres-ft/migrations]
# Prints one JSON line per check (before = official schema, so ok=false there is the bug shown) and exits 1 if any check after the migration fails.
set -euo pipefail
cd "$(dirname "$(realpath "$0")")/../../.."
SRC=$(realpath "${1:-source/migrations}")
FT=$(realpath "${2:-proposals/postgres-ft/migrations}")
C=sb-ft-migtest-$RANDOM
trap 'docker rm -f $C >/dev/null 2>&1 || true' EXIT
docker run -d --name $C -e POSTGRES_PASSWORD=x -e POSTGRES_DB=t -v "$SRC":/src:ro -v "$FT":/ft:ro postgres:17-alpine >/dev/null
until docker exec $C pg_isready -U postgres -d t -q 2>/dev/null; do sleep 0.5; done
sleep 1
q() { docker exec -i $C psql -XAtq -v ON_ERROR_STOP=1 -U postgres -d t "$@"; }
for f in 20251009121900_init 20260901074337_sensorgroups 20261116120000_sensor_entity; do q -1 -f /src/$f.up.sql >/dev/null; done

failures=0
check() {   # check <phase> <name> <actual> <expected>
    local ok=true
    [[ $3 == "$4" ]] || ok=false
    printf '{"phase": "%s", "check": "%s", "actual": "%s", "expected": "%s", "ok": %s}\n' "$1" "$2" "$3" "$4" "$ok"
    [[ $1 == before || $ok == true ]] || failures=$((failures + 1))
}

# Two sensors made the way the backend makes them: A has an INCREMENTAL column, B is a ring buffer of 3 rows.
q >/dev/null <<'SQL'
INSERT INTO sensor_entity (id, kind, name) VALUES ('aaaaaaaa-0000-0000-0000-000000000001', 1, 'A'), ('bbbbbbbb-0000-0000-0000-000000000002', 1, 'B');
INSERT INTO sensor (id, storage_type, storage_params) VALUES
  ('aaaaaaaa-0000-0000-0000-000000000001', '"DEFAULT"', 'null'),
  ('bbbbbbbb-0000-0000-0000-000000000002', '"RINGBUFFERCOUNT"', '{"count":3}');
INSERT INTO sensor_entity_schema (entity_id, col_name, col_type, col_ingest) VALUES
  ('aaaaaaaa-0000-0000-0000-000000000001', 'cnt', 1, 1), ('bbbbbbbb-0000-0000-0000-000000000002', 'v', 1, 0);
CREATE TABLE s_aaaaaaaa000000000000000000000001 (created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, data_key int4 NOT NULL, CHECK(created_at <= CURRENT_TIMESTAMP), "cnt" integer);
CREATE INDEX ON s_aaaaaaaa000000000000000000000001 (created_at DESC);
CREATE TABLE s_bbbbbbbb000000000000000000000002 (created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, data_key int4 NOT NULL, CHECK(created_at <= CURRENT_TIMESTAMP), "v" integer);
CREATE INDEX ON s_bbbbbbbb000000000000000000000002 (created_at DESC);
SELECT create_sensor_column_ingest_incremental('s_aaaaaaaa000000000000000000000001', 'cnt');
SELECT sync_storage_mode_trigger('bbbbbbbb-0000-0000-0000-000000000002', NULL);
INSERT INTO s_aaaaaaaa000000000000000000000001 (cnt, data_key) SELECT 1, data_key FROM sensor WHERE id='aaaaaaaa-0000-0000-0000-000000000001';
SQL
A=s_aaaaaaaa000000000000000000000001; B=s_bbbbbbbb000000000000000000000002
KA=$(q -c "SELECT data_key FROM sensor WHERE id='aaaaaaaa-0000-0000-0000-000000000001'")
KB=$(q -c "SELECT data_key FROM sensor WHERE id='bbbbbbbb-0000-0000-0000-000000000002'")

race() {   # 20 concurrent transactions each add 1 to the INCREMENTAL column; the right final total is 20
    q -c "TRUNCATE $A"
    for i in $(seq 20); do q -c "BEGIN; INSERT INTO $A (cnt, data_key) VALUES (1, $KA); SELECT pg_sleep(0.2); COMMIT;" >/dev/null & done
    wait
    check "$1" incremental_race_total "$(q -c "SELECT max(cnt) FROM $A")" 20
}
batch_order() {   # one batch of 3 rows sharing created_at: running totals must be 1,2,3 in insertion order
    q -c "TRUNCATE $A"
    q -c "INSERT INTO $A (cnt, data_key) VALUES (1,$KA),(1,$KA),(1,$KA)"
    check "$1" incremental_batch_total "$(q -c "SELECT max(cnt) FROM $A")" 3
}
ring() {   # one batch of 5 rows (same created_at) into a ring buffer of 3; the right survivors are 3,4,5
    q -c "TRUNCATE $B"
    q -c "INSERT INTO $B (v, data_key) VALUES (1,$KB),(2,$KB),(3,$KB),(4,$KB),(5,$KB)"
    check "$1" ring_buffer_survivors "$(q -c "SELECT string_agg(v::text, ',' ORDER BY v) FROM $B")" 3,4,5
}
ring_race() {   # 10 concurrent single-row inserts into a ring buffer of 3: at most 3 rows may remain
    q -c "TRUNCATE $B"
    for i in $(seq 10); do q -c "BEGIN; INSERT INTO $B (v, data_key) VALUES ($i, $KB); SELECT pg_sleep(0.2); COMMIT;" >/dev/null & done
    wait
    check "$1" ring_buffer_concurrent_rows "$(q -c "SELECT count(*) FROM $B")" 3
}

race before
batch_order before
ring before
ring_race before
q -c "TRUNCATE $A"
q -c "INSERT INTO $A (cnt, data_key) VALUES (5, $KA)"; q -c "INSERT INTO $A (cnt, data_key) VALUES (5, $KA)"
check before retry_rows "$(q -c "SELECT count(*) FROM $A")" 1

q -1 -f /ft/20261215120000_fault_tolerance.up.sql >/dev/null
check after columns "$(q -c "SELECT string_agg(column_name, ',' ORDER BY ordinal_position) FROM information_schema.columns WHERE table_name='$A'")" created_at,data_key,cnt,ingest_id,row_seq
race after
batch_order after
ring after
ring_race after
# The prototype's exact insert: per-row id "<ingest_id>:<row index>", ON CONFLICT DO NOTHING without a target.
q -c "TRUNCATE $A"
INS="INSERT INTO $A (cnt, data_key, ingest_id) VALUES (5, $KA, 'r-1:0') ON CONFLICT DO NOTHING"
q -c "$INS"; q -c "$INS"
check after retry_rows "$(q -c "SELECT count(*) FROM $A")" 1
check after retry_total "$(q -c "SELECT max(cnt) FROM $A")" 5
q -c "TRUNCATE $A"
q -c "INSERT INTO $A (cnt, data_key, ingest_id) VALUES (1,$KA,'r-2:0'),(1,$KA,'r-2:0'),(1,$KA,NULL),(1,$KA,NULL) ON CONFLICT DO NOTHING"
check after batch_dedup_rows "$(q -c "SELECT count(*) FROM $A")" 3
check after batch_dedup_totals "$(q -c "SELECT string_agg(cnt::text, ',' ORDER BY row_seq) FROM $A")" 1,2,3
q -1 -f /ft/20261215120000_fault_tolerance.up.sql >/dev/null
check after reapply_unique_indexes "$(q -c "SELECT count(*) FROM pg_index WHERE indrelid='$A'::regclass AND indisunique")" 1

q -1 -f /ft/20261215120000_fault_tolerance.down.sql >/dev/null
check down columns "$(q -c "SELECT string_agg(column_name, ',' ORDER BY ordinal_position) FROM information_schema.columns WHERE table_name='$A'")" created_at,data_key,cnt
q -c "TRUNCATE $A"; q -c "INSERT INTO $A (cnt, data_key) VALUES (2, $KA)"
check down incremental_still_works "$(q -c "SELECT max(cnt) FROM $A")" 2
q -1 -f /ft/20261215120000_fault_tolerance.up.sql >/dev/null
check down reapply_up "$(q -c "SELECT count(*) FROM information_schema.columns WHERE table_name='$A' AND column_name IN ('ingest_id','row_seq')")" 2

printf '{"kind": "test_summary", "failures": %s, "passed": %s}\n' "$failures" "$( (( failures == 0 )) && echo true || echo false)"
exit $(( failures > 0 ))
