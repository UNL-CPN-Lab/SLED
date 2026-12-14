#!/usr/bin/env bash
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# server.sh — start the servers of every app in APPS (config.py) in the 5G core's network.
#
#   ./server.sh          start them (builds the server image the first time)
#   ./server.sh stop     stop them and save what they printed into server_log/
#
# Each Python server runs as a container inside the core container's network (CORE_CONTAINER), so the UE reaches it
# at CORE:<port>; Bulk Transfer's iperf3 (or, on an HPC tier, its relay) runs inside the core container itself.
set -eu
cd "$(dirname "$0")"

IMAGE=app-layer-server                       # built from common/docker/Dockerfile
CORE_CONTAINER=$(python3 -c "import config; print(config.CORE_CONTAINER)")
APPS=$(python3 -c "import config; print(' '.join(config.APPS))")
LOG_DIR="$PWD/server_log"                    # /app/log inside the containers
CONTAINERED="video_analytics telemetry lidar message_log"   # apps whose server.py runs in a container

name_of() { echo "${1//_/-}-server"; }      # video_analytics -> video-analytics-server

if [ "${1:-}" = "stop" ]; then
  for app in $CONTAINERED; do
    n=$(name_of "$app")
    docker inspect "$n" >/dev/null 2>&1 || continue
    docker stop "$n" >/dev/null 2>&1 || true
    docker logs "$n" > "$LOG_DIR/${app}_server.txt" 2>&1 || true
  done
  echo "servers stopped - their output is in $LOG_DIR"
  exit 0
fi

docker image inspect "$IMAGE" >/dev/null 2>&1 || docker build -t "$IMAGE" common/docker/
for app in $CONTAINERED; do docker rm -f "$(name_of "$app")" >/dev/null 2>&1 || true; done
# the earlier layout named the Video Analytics server camera-server; one left in this core's network holds port 9100
core_id=$(docker inspect -f '{{.Id}}' "$CORE_CONTAINER" 2>/dev/null || true)
if [ -n "$core_id" ] && [ "$(docker inspect -f '{{.HostConfig.NetworkMode}}' camera-server 2>/dev/null)" = "container:$core_id" ]; then
  echo "removing the old camera-server container (earlier layout) from $CORE_CONTAINER's network"
  docker rm -f camera-server >/dev/null
fi
# the servers append to their log files, so a previous run's folder is moved aside, not reused
if [ -d "$LOG_DIR" ] && [ -n "$(ls -A "$LOG_DIR")" ]; then
  mv "$LOG_DIR" "$LOG_DIR.$(date +%Y%m%d-%H%M%S)"
fi
mkdir -p "$LOG_DIR"

GPU=""
command -v nvidia-smi >/dev/null 2>&1 && GPU="--gpus all"

for app in $APPS; do
  case " $CONTAINERED " in
    *" $app "*)
      gpu=""; [ "$app" = video_analytics ] && gpu="$GPU"
      docker run -d --name "$(name_of "$app")" --network "container:$CORE_CONTAINER" $gpu \
        -v "$PWD:/app/v2:ro" -v "$LOG_DIR:/app/log" "$IMAGE" \
        python3 -u "/app/v2/apps/$app/server.py" >/dev/null ;;
    *) python3 "apps/$app/server.py" ;;      # bulk_transfer: iperf3 (or the HPC relay) inside the core container
  esac
done

# wait until each containerised server says it is listening (the camera server first loads its model)
for app in $APPS; do
  case " $CONTAINERED " in *" $app "*) ;; *) continue ;; esac
  n=$(name_of "$app")
  for _ in $(seq 1 60); do
    docker logs "$n" 2>&1 | grep -qi "listening" && break
    sleep 2
  done
  docker logs "$n" 2>&1 | grep -qi "listening" \
    || { echo "$app server did not start:"; docker logs "$n" 2>&1 | tail -5; exit 1; }
done
echo "servers up ($APPS) - run ./client.sh on the UE. Server logs: $LOG_DIR"
