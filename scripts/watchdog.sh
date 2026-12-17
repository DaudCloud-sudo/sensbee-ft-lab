#!/usr/bin/env bash
# Independent safety net for tests that stop, kill or pause the transform worker, the backend or PostgreSQL:
# after DELAY seconds (default 90) it unpauses the worker and starts all three again. It does nothing else,
# and it is harmless if they are already running. It survives the test being interrupted.
#   scripts/watchdog.sh [DELAY]   arm (cancels any older watchdog first)
#   scripts/watchdog.sh cancel    disarm (run.sh does this when a test ends normally)
set -euo pipefail
cd "$(dirname "$(realpath "$0")")/.."
mkdir -p evidence
pidfile=evidence/watchdog.pid
cancel() {
    if [[ -f $pidfile ]]; then
        # The watchdog runs in its own process group (setsid), so this ends its sleep too.
        kill -- "-$(<"$pidfile")" 2>/dev/null || true
        rm -f "$pidfile"
    fi
}
if [[ ${1:-} == cancel ]]; then cancel; echo "watchdog disarmed"; exit 0; fi
delay=${1:-90}
[[ $delay =~ ^[0-9]+$ && $delay -ge 30 && $delay -le 600 ]] || { echo "usage: $0 [30-600 seconds] | cancel" >&2; exit 2; }
cancel
log="evidence/watchdog-$(date +%Y%m%dT%H%M%S).log"
# setsid is Linux-only; perl gives the same new process group on macOS.
if command -v setsid >/dev/null; then newgroup=(setsid); else newgroup=(perl -e 'setpgrp(0, 0); exec @ARGV'); fi
"${newgroup[@]}" nohup bash -c "sleep $delay; echo \"watchdog fired \$(date -Iseconds)\"; docker compose unpause sb-service-transform 2>/dev/null; docker compose start sb-postgres sb-service-transform sb-sensbee; echo exit=\$?" \
    >"$log" 2>&1 </dev/null &
echo $! > "$pidfile"
echo "watchdog armed: unpauses/starts sb-postgres, sb-service-transform and sb-sensbee in ${delay}s (log: $log)"
