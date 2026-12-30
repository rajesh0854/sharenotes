#!/usr/bin/env bash
# Speed check on simulated links. Runs in a private network namespace (Linux, no root needed),
# so your real network and your real ShareNotes data are never touched.
#
#   tests/bench.sh
#
# Targets: no limit >= 400 MB/s, clean link >= 8.8 MB/s, lossy link >= 3 MB/s, small files < 2 s.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [[ "${1:-}" != --inside ]]; then
  exec unshare -rn bash "$0" --inside
fi

TMP="$(mktemp -d)"
export SHARE_DATA_DIR="$TMP/data" SHARE_DISCOVERY_PORT=41999 SHARE_PIN="" PYTHONDONTWRITEBYTECODE=1
ip link set lo up
python3 "$ROOT/server.py" --host 127.0.0.1 --port 18080 >/dev/null &
SERVER=$!
trap 'kill "$SERVER" 2>/dev/null; rm -rf -- "${TMP:?}"' EXIT
sleep 1

head -c 1G /dev/urandom >"$TMP/huge.bin"
mkdir "$TMP/small"
for i in {1..100}; do head -c 20K /dev/urandom >"$TMP/small/$i"; done

send() { # label, path
  printf '  %-22s ' "$1"
  python3 "$ROOT/find_notes.py" --url http://127.0.0.1:18080 send "$2" | tail -n 1
}
fresh() { head -c 24M /dev/urandom >"$TMP/$1.bin"; }

echo "No limit"
send "1 GB file" "$TMP/huge.bin"

ip link set lo mtu 1500
for link in "Clean link:delay 15ms" "Weak link:delay 15ms loss 0.5%"; do
  echo "${link%%:*} (100 Mbit/s, ${link#*:})"
  # shellcheck disable=SC2086
  tc qdisc replace dev lo root netem rate 100mbit ${link#*:} limit 2000
  for n in 1 2 3; do
    fresh "$n"
    send "24 MB file, run $n" "$TMP/$n.bin"
  done
  touch "$TMP"/small/*
  send "100 small files" "$TMP/small"
done
