#!/usr/bin/env bash
# Live demo: runs the fault tests through run.sh and prints each result as a plain-English card.
# The raw JSON still goes to evidence/ exactly as with run.sh.
#
#   bash demo.sh                 list the tests
#   bash demo.sh F2              run one test (several: bash demo.sh F1 F2 F12)
#   bash demo.sh all [--pause]   run F1..F13, then a summary table (--pause: wait for Enter between tests)
#   bash demo.sh proof           the acceptance test (40 readings, 4 crashes)
#   bash demo.sh show F2|all     show the LAST SAVED result again, without touching the lab (no lab needed)
#   bash demo.sh summary         one-line table of the last saved results
set -uo pipefail
cd "$(dirname "$(realpath "$0")")"
report() { python3 -I tests/lab-tests/demo_report.py "$@"; }
ALL=($(awk -F'\t' '/^F/ {print $1}' tests/catalog.tsv))

# run.sh cases per test id, one per line, from tests/catalog.tsv
cases() { local c; c=$(awk -F'\t' -v id="$1" '$1 == id {print $2}' tests/catalog.tsv); [[ -n $c ]] && tr ',' '\n' <<< "$c"; }
# newest saved evidence folder for one run.sh case (the folder name is <case>-<8 random characters>)
latest() { local n=${1/ --retry/-retry}; ls -td evidence/"$n"-???????? 2>/dev/null | head -1; }

run_test() {
    local t=$1 c
    cases "$t" >/dev/null || { echo "unknown test: $t" >&2; return 2; }
    printf '\n>>> %s: running (about 1-3 minutes) ...\n' "$t"
    { bash ./run.sh "$t" || true; } | report live "$t"
}
show_test() {
    local t=$1 c f folders=()
    while read -r c; do f=$(latest "$c"); [[ -n $f ]] && folders+=("$f"); done < <(cases "$t")
    if [[ ${#folders[@]} == 0 ]]; then echo "$t: no saved result yet (run: bash demo.sh $t)"; return; fi
    report show "$t" "${folders[@]}"
}
summary() {
    local args=() t c f
    for t in "${ALL[@]}" PROOF; do
        args+=("$t")
        while read -r c; do f=$(latest "$c"); [[ -n $f ]] && args+=("$f"); done < <(cases "$t")
    done
    report table "${args[@]}"
}
known() { bash ./run.sh known >/dev/null 2>&1 || { echo "The lab is not ready: run  bash ./run.sh known  and read its message." >&2; exit 1; }; }

case ${1:-} in
    ""|help|-h)
        echo "Tests (tests/catalog.tsv):"; awk -F'\t' '!/^#/ {printf "  %-6s %-34s %s\n", $1, $2, $3}' tests/catalog.tsv
        sed -n '4,10p' "$0" | sed 's/^# \{0,1\}//' ;;
    show)
        shift; [[ ${1:-all} == all ]] && set -- "${ALL[@]}" PROOF
        for t in "$@"; do show_test "${t^^}"; done; summary ;;
    summary) summary ;;
    all)
        pause=${2:-}; known
        for t in "${ALL[@]}"; do run_test "$t"; [[ $pause == --pause ]] && read -rp $'\nPress Enter for the next test ' _; done
        summary ;;
    proof) known; run_test PROOF ;;
    *) known; for t in "$@"; do run_test "${t^^}"; done ;;
esac
