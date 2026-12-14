#!/usr/bin/env bash
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# client.sh — run one test. Everything it needs is in config.py.
#
# Runs the probe, then the client of every app in APPS (config.py) together for DURATION_S seconds.
# Everything it prints is also kept as results/client.txt (OUT_DIR in config.py).
set -u
cd "$(dirname "$0")"
OUT=$(python3 -c "import config; print(config.OUT_DIR)")
APPS=$(python3 -c "import config; print(' '.join(config.APPS))")
mkdir -p "$OUT"

run_clients() {
  python3 common/probe.py || { echo "servers not ready - nothing was sent"; return 1; }
  for app in $APPS; do
    python3 "apps/$app/client.py" &
  done
  wait
  echo "done - results are in $OUT"
}
run_clients 2>&1 | tee "$OUT/client.txt"
exit "${PIPESTATUS[0]}"
