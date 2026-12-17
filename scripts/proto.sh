#!/usr/bin/env bash
# Switch the lab backend between official SensBee and the minimal-fix prototype.
#   scripts/proto.sh on    rebuild source-proto/ = pin + patches/minimal-fix.patch, build and start it
#   scripts/proto.sh off   back to the unmodified backend built from source/
#   scripts/proto.sh cachesync   official pin + the existing cargo feature cache_sync (off in the official build) + patches/cache-sync-lab-fix.py
# Only sb-sensbee and sb-service-transform change; the database and Mosquitto stay as they are.
set -euo pipefail
cd "$(dirname "$(realpath "$0")")/.."
pin=$(<SENSBEE_PIN)
case ${1:-} in
  on)
    rm -rf source-proto
    git clone --quiet source source-proto
    git -C source-proto -c advice.detachedHead=false checkout --quiet "$pin"
    git -C source-proto remote set-url --push origin DISABLED-lab-copy-is-read-only
    git -C source-proto apply --whitespace=nowarn ../patches/minimal-fix.patch
    export PROTO_PATCH_ID; PROTO_PATCH_ID=$(sha256sum patches/minimal-fix.patch | cut -c1-12)
    docker compose -f compose.yaml -f compose.proto.yaml up -d --build --wait sb-sensbee sb-service-transform
    echo "prototype backend and worker running (minimal-fix-$PROTO_PATCH_ID). Next: bash ./run.sh known"
    ;;
  off)
    docker compose up -d --build --wait sb-sensbee sb-service-transform
    echo "official backend and worker running. Next: bash ./run.sh known"
    ;;
  cachesync)
    rm -rf source-cachesync
    git clone --quiet source source-cachesync
    git -C source-cachesync -c advice.detachedHead=false checkout --quiet "$pin"
    git -C source-cachesync remote set-url --push origin DISABLED-lab-copy-is-read-only
    # Enable the synchronized cache that SensBee already contains.
    sed -i 's|cargo build --release \&\&|cargo build --release --features cache_sync \&\&|' source-cachesync/Dockerfile
    grep -q -- '--features cache_sync' source-cachesync/Dockerfile || { echo "Dockerfile build line not found" >&2; exit 1; }
    # At the pin the feature does not compile and then hangs the server; lab fix, see the script's docstring.
    python3 -I patches/cache-sync-lab-fix.py source-cachesync
    docker compose -f compose.yaml -f compose.cachesync.yaml up -d --build --wait sb-sensbee
    echo "official backend with cache_sync running. Next: bash ./run.sh two-backends"
    ;;
  *) echo "usage: $0 on|off|cachesync" >&2; exit 2 ;;
esac
