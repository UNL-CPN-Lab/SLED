#!/usr/bin/env bash
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# collect.sh — gather one run into runs/<date-time>/ and postprocess it.
#
# A run leaves the client files in results/ (client.sh) and the server files in
# server_log/ (server.sh stop). Over the air those are on two machines: copy the
# UE host's results/ into this results/ first. Then:
#
#   ./collect.sh      ->  runs/20260911-013000/  rm_*  client.txt  server_log/  config.py  metrics/
set -eu
cd "$(dirname "$0")"
RUN="runs/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$RUN"
ls results/rm_* >/dev/null 2>&1 || { echo "no client results in results/ - run client.sh first (over the air: copy the UE host's results/ here)"; exit 1; }
cp results/rm_* "$RUN"/
[ -f results/client.txt ] && cp results/client.txt "$RUN"/
[ -d server_log ] && cp -r server_log "$RUN/server_log" || echo "no server_log/ here (over the air it is on the core machine: copy it into $RUN/)"
cp config.py "$RUN"/                       # the exact record of what the run used
python3 common/postprocess_metrics.py "$RUN"
echo "collected in $RUN"
