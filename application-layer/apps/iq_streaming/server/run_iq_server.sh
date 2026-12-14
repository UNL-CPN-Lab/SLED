#!/usr/bin/env bash
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
# run_iq_server.sh — start / stop / show the IQ slice server (SD5) on the workstation.
#
#   ./run_iq_server.sh start    start container iq-server inside the 5G core's network namespace
#                               (extra args go to iq_server.py, e.g. `start --max-pairs 6000` for faster captures)
#   ./run_iq_server.sh stop     docker stop it (it prints its SUMMARY on SIGTERM) and save its output
#   ./run_iq_server.sh status   is it running, and the last lines it printed
#   ./run_iq_server.sh logs     follow its output
#
# Same pattern as app_layer/server.sh: the container joins the core container's network
# (--network container:open5gs-5gc), so the server answers at the core's own address, 10.55.0.10:9520.
# The iq_slice folder is mounted read-only at /app/iq, so editing config_iq.py never needs a rebuild.
# The image is python:3.11-slim (standard library only; already on the workstation). This script never
# builds or pulls an image, never touches any other container, and never uses docker compose.
# SigMF files land in config_iq.IQ_RUNTIME_ROOT (/home/user/iq_runtime/sigmf/YYYYMMDD/), owned by
# the user who runs this script (--user).
set -eu
cd "$(dirname "$0")/.."                                # the iq_slice folder
IQ_DIR=$PWD
cfg() { python3 -B -c "import config_iq as c; print(c.$1)"; }
CORE_CONTAINER=$(cfg CORE_CONTAINER)
NAME=$(cfg SERVER_CONTAINER)
IMAGE=$(cfg SERVER_IMAGE)
RT=$(cfg IQ_RUNTIME_ROOT)
BIND=$(cfg SERVER_BIND)
PORT=$(cfg SERVER_PORT)
LOG_DIR="$IQ_DIR/server_log"

case "${1:-status}" in
  start)
    if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
      echo "image $IMAGE is not on this host (this script never builds or pulls)"; exit 1
    fi
    if [ "$(docker inspect -f '{{.State.Running}}' "$CORE_CONTAINER" 2>/dev/null || true)" != "true" ]; then
      echo "core container $CORE_CONTAINER is not running: start the core first"; exit 1
    fi
    docker rm -f "$NAME" >/dev/null 2>&1 || true        # only our own, previously stopped, container
    mkdir -p "$RT" "$LOG_DIR"
    docker run -d --name "$NAME" --network "container:$CORE_CONTAINER" --user "$(id -u):$(id -g)" \
      -v "$IQ_DIR:/app/iq:ro" -v "$RT:/iq_runtime" "$IMAGE" \
      python3 -u -B /app/iq/server/iq_server.py --runtime-root /iq_runtime --bind "$BIND" --port "$PORT" "${@:2}" >/dev/null
    for _ in $(seq 1 30); do
      if docker logs "$NAME" 2>&1 | grep -q "IQ listening"; then break; fi
      sleep 1
    done
    if docker logs "$NAME" 2>&1 | grep "IQ listening"; then
      echo "iq server up in $CORE_CONTAINER's netns; SigMF -> $RT/sigmf/"
    else
      echo "iq server did not start:"; docker logs "$NAME" 2>&1 | tail -20; exit 1
    fi
    ;;
  stop)
    mkdir -p "$LOG_DIR"
    docker stop "$NAME" >/dev/null 2>&1 || true
    OUT="$LOG_DIR/iq_server.$(date +%Y%m%d-%H%M%S).txt"
    docker logs "$NAME" > "$OUT" 2>&1 || true
    grep "^SUMMARY" "$OUT" || echo "(no SUMMARY line in $OUT)"
    echo "iq server stopped - its output is in $OUT"
    ;;
  status)
    docker ps -a --filter "name=^${NAME}\$" --format '{{.Names}} {{.Status}} {{.Image}}'
    docker logs --tail 5 "$NAME" 2>&1 || true
    ;;
  logs)
    docker logs -f "$NAME"
    ;;
  *)
    echo "usage: $0 start|stop|status|logs"; exit 2
    ;;
esac
