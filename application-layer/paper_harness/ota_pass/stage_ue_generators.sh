#!/usr/bin/env bash
# stage_ue_generators.sh — put the UE-side load generators and camera frame pool into /tmp
# on the UE machine, where ul_pass.sh and dl_pass.sh expect them.
#
# WHY THIS EXISTS
# ---------------
# ul_pass.sh:66 runs `bash /tmp/uldl_multi.sh` on the UE, and that launcher reads three more
# things from /tmp: udp_yolo_sender.py, robot_telemetry_sender.py, and the camera frame pool
# /tmp/yolo_pool. None of it is in the repo copy on the UE — it was hand-staged in an earlier
# session and the notes assumed it would "persist since 08-12"
# (finalpaper/OUTDOOR_CHECKLIST.md:36). /tmp does not survive a reboot, and the UE machine has
# since been rebooted and re-addressed, so all of it was gone.
#
# Cost of not having this: every pass aborts one second in with "generators timed out or
# failed" and scores no-telemetry. On 2026-09-28 that killed a whole trial before anyone
# noticed, because the failure looks like a radio problem rather than a missing file.
#
# THE FRAME POOL IS AN EXPERIMENTAL PARAMETER, NOT AN ASSET
# ---------------------------------------------------------
# The camera slice's offered bitrate is frame_size x frame_rate. The pool used for the
# published numbers has a median frame of 36.2 kB, which at ~101 fps is 29.9 Mb/s — the
# paper's eMBB-VA UL cell is 30.6. Swapping in a different pool silently changes the offered
# load and makes the numbers incomparable: /tmp/pool_pc on the workstation, for instance, holds
# 200 kB frames and would offer ~5x the load. So this script stages ONE named pool and prints
# its frame statistics, and the run log should record which pool was used.
#
# Usage:
#   bash app_layer/paper_harness/ota_pass/stage_ue_generators.sh            # stage and verify
#   POOL_SRC=/path/to/other/pool bash .../stage_ue_generators.sh
set -u
R=$(cd "$(dirname "$0")/../../.." && pwd)   # the repo root (this file is app_layer/<dir>/<dir>/)
cd "$R"
. "$R/app_layer/common/site_env.sh"; site_need UE_HOST UE_USER   # app_layer/site.env
SSHO="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=15"
: "${SSHPASS:?set SSHPASS in the environment}"
export SSHPASS

# the pool behind the published numbers (36.2 kB median). Lives OUTSIDE the repo, which is
# why it survived the /tmp wipe.
POOL_SRC=${POOL_SRC:-$R/app_layer/apps/video_analytics/data}   # the same 300 frames; was RAN_Research/pools/yolo_360 until 2026-10-27
LAUNCHER=$R/app_layer/paper_harness/ota_pass/uldl_multi.sh
# the archived (paper-era) senders, not a newer copy — the gateway half was likewise pinned to
# app_layer/paper_harness/udp_yolo/server.py and verified byte-identical to the paper's
SENDERS=$R/app_layer/paper_harness/ue_client

ue(){ sshpass -e ssh $SSHO "$UE_USER@$UE_HOST" "$@"; }
say(){ echo "[stage] $*"; }

for f in "$LAUNCHER" "$SENDERS/udp_yolo_sender.py" "$SENDERS/robot_telemetry_sender.py"; do
  [ -r "$f" ] || { echo "MISSING locally: $f"; exit 1; }
done
[ -d "$POOL_SRC" ] || { echo "MISSING pool: $POOL_SRC"; exit 1; }

NPOOL=$(ls "$POOL_SRC"/*.jpg 2>/dev/null | wc -l)
[ "$NPOOL" -ge 50 ] || { echo "pool $POOL_SRC has only $NPOOL jpg — refusing to stage"; exit 1; }
say "pool source: $POOL_SRC"
python3 - "$POOL_SRC" <<'PY'
import os, statistics as st, sys
p = sys.argv[1]
s = [os.path.getsize(os.path.join(p, f)) for f in os.listdir(p) if f.endswith(".jpg")]
print(f"[stage]   {len(s)} frames, median {st.median(s)/1024:.1f} kB "
      f"(implies {st.median(s)*8*101/1e6:.1f} Mb/s at 101 fps; paper eMBB-VA UL = 30.6)")
PY

say "staging scripts to $UE_USER@$UE_HOST:/tmp"
sshpass -e rsync -az -e "ssh $SSHO" "$LAUNCHER" "$UE_USER@$UE_HOST:/tmp/uldl_multi.sh"
sshpass -e rsync -az -e "ssh $SSHO" "$SENDERS/udp_yolo_sender.py" \
  "$SENDERS/robot_telemetry_sender.py" "$UE_USER@$UE_HOST:/tmp/"
say "staging $NPOOL frames to /tmp/yolo_pool (rsync, so a re-run is cheap)"
ue 'mkdir -p /tmp/yolo_pool'
sshpass -e rsync -az --delete -e "ssh $SSHO" "$POOL_SRC/" "$UE_USER@$UE_HOST:/tmp/yolo_pool/"

say "verifying on the UE"
ue 'set -e
  for f in /tmp/uldl_multi.sh /tmp/udp_yolo_sender.py /tmp/robot_telemetry_sender.py; do
    [ -r "$f" ] || { echo "  MISSING $f"; exit 1; }
    echo "  ok $f ($(stat -c%s "$f") B)"
  done
  n=$(ls /tmp/yolo_pool/*.jpg 2>/dev/null | wc -l)
  echo "  ok /tmp/yolo_pool ($n jpg)"
  [ "$n" -ge 50 ] || { echo "  pool too small"; exit 1; }
  python3 -c "import sys; sys.exit(0)" && echo "  ok python3 present"
  command -v iperf3 >/dev/null && echo "  ok iperf3 present" || { echo "  MISSING iperf3"; exit 1; }
  # the senders import third-party modules; fail here rather than one second into a pass
  python3 -c "import socket,struct,json,csv,argparse" && echo "  ok sender stdlib imports"
'
say "done — ul_pass.sh / dl_pass.sh can now launch generators"
