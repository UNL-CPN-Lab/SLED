#!/usr/bin/env bash
# rfsim_pass.sh — run the app layer end to end on the RF simulator (was finalpaper/scripts/rfsim_v2_pass.sh, written for
# app_layer_v2 before it became app_layer/; paths updated 2026-10-27, not re-run since).
#
#   1. bring up configs/config2-multi-upf-tdm (core + 3 UPFs + gnb + nrue)
#   2. wait for the UE's three tunnels, check TDM_ROUND_ROBIN on the gnb
#   3. start the servers with the package's own server.sh (core's network namespace)
#   4. stage the v2 tree + image pool into the nrue container, run client.sh there
#   5. collect results the way ul_pass.sh does, then postprocess
#
# Usage:  DUR=120 app_layer/rig/rfsim_pass.sh [run_dir]
#
# Only the UE container is exec'd into: on rfsim the tunnels live INSIDE nrue,
# there is no radio to starve. (The OTA rule "never docker exec traffic into the
# ue container" is about the real softmodem on the laptop.)
set -u
R=$(cd "$(dirname "$0")/../.." && pwd)   # the repo root (this file is app_layer/rig/)
CFG=$R/configs/config2-multi-upf-tdm
V2=$R/app_layer
POOL=$R/app_layer/apps/video_analytics/data
DUR=${DUR:-120}
D=${1:-finalpaper/rfsim_v2/$(date +%Y%m%d_%H%M%S)}
CORE=open5gs-cp                      # rfsim name for the control-plane container
log(){ echo "[$(date +%H:%M:%S)] $*" | tee -a "$R/$D/pass.log"; }
mkdir -p "$R/$D/_stage"

# ---- 1. the 5G stack ----------------------------------------------------
cd "$CFG"
docker compose --env-file ../../.env up -d 2>&1 | tail -3
cd "$R"

# ---- 2. tunnels + scheduler check ---------------------------------------
log "waiting for 3 oaitun tunnels in nrue (up to 240 s)"
for t in $(seq 1 120); do
  n=$(docker exec nrue ip -o -4 addr 2>/dev/null | grep -c oaitun)
  [ "${n:-0}" -ge 3 ] && break; sleep 2
done
[ "${n:-0}" -ge 3 ] || { log "ABORT: only ${n:-0} tunnels came up"; docker logs nrue --tail 20; exit 1; }
sleep 25                             # start-ue.sh needs 20 s after the first tunnel to set policy routing
docker exec nrue ip -o -4 addr | grep oaitun | tee -a "$R/$D/pass.log"
docker exec gnb env | grep TDM_ROUND_ROBIN | tee -a "$R/$D/pass.log"

# ---- 3. a config.py for this run --------------------------------------
# The repo's config.py describes the OTA rig. Patch a COPY for rfsim and keep
# the copy with the results.
rm -rf "$R/$D/_stage/v2"; rsync -a --exclude Archive --exclude ns_ss --exclude paper_harness --exclude rig --exclude pools --exclude __pycache__ \
  --exclude "data*" --exclude continual_learning --exclude iq_streaming --exclude digital_twin --exclude lidar --exclude message_log \
  "$V2/" "$R/$D/_stage/v2/"
sed -i \
  -e "s|^DURATION_S = .*|DURATION_S = $DUR|" \
  -e 's|^OUT_DIR = .*|OUT_DIR = "/tmp/v2out"|' \
  -e 's|^CORE_CONTAINER = .*|CORE_CONTAINER = "open5gs-cp"|' \
  "$R/$D/_stage/v2/config.py"
cp "$R/$D/_stage/v2/config.py" "$R/$D/config.py"

# ---- 4. servers, with the package's own server.sh ------------------------
# The staged config.py says CORE_CONTAINER = "open5gs-cp", so server.sh puts the
# two containers in the rfsim core's netns; their logs land in _stage/v2/server_log.
( cd "$R/$D/_stage/v2" && ./server.sh ) 2>&1 | tee -a "$R/$D/pass.log"
[ "${PIPESTATUS[0]}" -eq 0 ] || { log "ABORT: server.sh failed"; exit 1; }
log "servers up"

# ---- 5. stage into the UE and run --------------------------------------
docker exec nrue rm -rf /tmp/v2 /tmp/yolo_pool /tmp/v2out
docker cp "$R/$D/_stage/v2" nrue:/tmp/v2
docker cp "$POOL" nrue:/tmp/yolo_pool
docker exec nrue mkdir -p /tmp/v2out

rx(){ docker exec "$1" cat /sys/class/net/"$2"/statistics/rx_bytes; }
u0=$(rx upf-s1 ogstun1); i0=$(rx upf-s8 ogstun2); t0=$(rx upf-s3 ogstun3); T0=$(date +%s)
log "client.sh starting in nrue (DUR=$DUR)"
docker exec nrue bash /tmp/v2/client.sh 2>&1 | tee "$R/$D/client.txt"
EL=$(( $(date +%s) - T0 ))
u1=$(rx upf-s1 ogstun1); i1=$(rx upf-s8 ogstun2); t1=$(rx upf-s3 ogstun3)
python3 -c "print('    UPF up delivered: cam %.2f | iperf %.2f | telem %.2f Mbit/s  (window %ds)'%(
 ($u1-$u0)*8/$EL/1e6,($i1-$i0)*8/$EL/1e6,($t1-$t0)*8/$EL/1e6,$EL))" | tee -a "$R/$D/upf_delivered.txt" | tee -a "$R/$D/pass.log"
echo "dir=up window_s=$EL cam_bytes=$((u1-u0)) iperf_bytes=$((i1-i0)) telem_bytes=$((t1-t0))" >> "$R/$D/upf_delivered.txt"

# ---- 6. collect ----------------------------------------------------------
# the camera server prints its SUMMARY after CAMERA_SERVER_SUMMARY_IDLE_S of silence,
# which starts once its queue has drained; wait for the line, up to 5 min
for t in $(seq 1 150); do docker logs video-analytics-server 2>&1 | grep -aq '^SUMMARY {' && break; sleep 2; done
docker cp nrue:/tmp/v2out/. "$R/$D/"
for f in "$R/$D"/rm_*; do [ -e "$f" ] && mv "$f" "$R/$D/$(basename "${f#*/rm_}")"; done
docker exec $CORE cat /tmp/ip5200.log > "$R/$D/iperf_srvside.txt" 2>/dev/null
( cd "$R/$D/_stage/v2" && ./server.sh stop ) | tee -a "$R/$D/pass.log"   # saves docker logs into server_log/
python3 "$R/$D/_stage/v2/postprocess_metrics.py" "$D" || log "  (postprocess_metrics failed)"
log "done -> $D"
