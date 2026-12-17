#!/usr/bin/env bash
# One-time setup on a new machine:
#   1. clone SensBee into source/ at the commit pinned in SENSBEE_PIN
#   2. create .env with a unique Compose project name and a random lab-only DB password
# Safe to rerun: it never overwrites an existing .env or a source/ at the right commit.
#
# SENSBEE_SRC can point at a local clone to avoid a network fetch:
#   SENSBEE_SRC=~/work/sensbee-main scripts/setup.sh
set -euo pipefail
cd "$(dirname "$(realpath "$0")")/.."
fail() { echo "setup: $*" >&2; exit 1; }

pin=$(<SENSBEE_PIN)
[[ $pin =~ ^[0-9a-f]{40}$ ]] || fail "SENSBEE_PIN must hold a full 40-character commit id"
src=${SENSBEE_SRC:-https://dbgit.prakinf.tu-ilmenau.de/code/sensbee.git}

if [[ ! -d source ]]; then
    echo "Cloning SensBee from $src ..."
    git clone --quiet "$src" source
fi
[[ -d source/.git ]] || fail "source/ exists but is not a git clone; move it away and rerun"
git -C source cat-file -e "$pin^{commit}" 2>/dev/null || git -C source fetch --quiet origin
git -C source -c advice.detachedHead=false checkout --quiet "$pin"
[[ -z $(git -C source status --porcelain) ]] || fail "source/ has local changes; tests must run on unmodified SensBee"
# Never push from the lab copy by accident.
git -C source remote set-url --push origin DISABLED-lab-copy-is-read-only
echo "source/ is at $pin"

if [[ -f .env ]]; then
    echo ".env exists, keeping it"
else
    umask 077
    printf 'COMPOSE_PROJECT_NAME=sensbee-lab-%s\nLAB_DB_PASSWORD=%s\nSENSBEE_PIN=%s\n' \
        "$(openssl rand -hex 4)" "$(openssl rand -hex 16)" "$pin" > .env
    echo "created .env (lab-only values; never commit it)"
fi
grep -q "^SENSBEE_PIN=$pin$" .env || fail ".env pins a different commit; update its SENSBEE_PIN line"
mkdir -p evidence
echo "Next: docker compose up -d --build --wait   (first build takes several minutes)"
echo "Then: bash ./run.sh known"
