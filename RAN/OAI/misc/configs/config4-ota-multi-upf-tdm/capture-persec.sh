#!/bin/bash
# Per-second capture for a config4 experiment. Runs on the UE host (audrey);
# docker-execs into the 'ue' container. ALWAYS samples the 3 per-slice tunnel
# counters at 1 Hz and writes to a UNIQUELY-NAMED CSV (no overwrite), for every
# experiment mode — the fix for the gap where iperf runs were summary-only and the
# app CSV got clobbered.
#
#   ./capture-persec.sh <TAG> <MODE> [DUR] [YOLO_PACE]
#     TAG        output basename -> /tmp/<TAG>_persec.csv on this host
#     MODE       iperf6030 | app-orig | app-swap    (control = app-* with SliceConf off on the gNB)
#     DUR        seconds (default 100)
#     YOLO_PACE  --pace-us for YOLO (default 9500 ~= SD1 share)
#
# Slice map: SD1=oaitun_ue1/10.45  SD8=oaitun_ue1p2/10.46  SD3=oaitun_ue1p3/10.47
# Server side (CP netns @10.55.0.10): iperf3 :5200-5210, YOLO :9100, telemetry :9000.
set -u
TAG="${1:?tag}"; MODE="${2:?mode: iperf6030|app-orig|app-swap}"; DUR="${3:-100}"; PACE="${4:-9500}"
CP=10.55.0.10
# discover the live base (attach IPs shift run to run)
BASE=$(docker exec ue ip -o -4 addr show oaitun_ue1 2>/dev/null | awk '{sub(/\/.*/,"",$4);print $4}')
[ -z "$BASE" ] && { echo "no oaitun_ue1 — attach first"; exit 1; }
B1="$BASE"; B8="${BASE/45/46}"; B3="${BASE/45/47}"
echo "[$TAG] mode=$MODE dur=$DUR base=$BASE"

docker exec ue sh -c 'rm -f /tmp/iperf_*.json /tmp/telem_out.txt /tmp/telem.csv /tmp/ystream_*.log'

launch_iperf () { docker exec -d ue sh -c "iperf3 -c $CP -p $1 -B $2 ${3:-} -t $DUR -J > /tmp/iperf_$4.json 2>&1"; }
launch_telem () { docker exec -d ue sh -c "python3 /tmp/telemetry_sender.py --host $CP --port 9000 --duration $DUR --interval-ms 20 --size 200 --csv /tmp/telem.csv --bind-dev $1 > /tmp/telem_out.txt 2>&1"; }
launch_yolo  () { for s in 1 2 3 4; do docker exec -d ue sh -c "python3 /tmp/udp_yolo_sender.py /tmp/yolo_big --host $CP --port 9100 --limit 2814 --no-wait --pace-every 3 --pace-us $PACE --image-id-start $((s*100000000)) --bind-dev oaitun_ue1 > /tmp/ystream_$s.log 2>&1"; done; }

case "$MODE" in
  iperf6030)  # greedy iperf on all 3 slices, UL (swap to add -R for a DL variant)
    launch_iperf 5200 "$B1" ""  sd1
    launch_iperf 5201 "$B8" ""  sd8
    launch_iperf 5202 "$B3" ""  sd3 ;;
  app-orig)   launch_yolo; launch_telem oaitun_ue1p2; launch_iperf 5200 "$B3" "" sd3 ;;   # telem/SD8, iperf/SD3
  app-swap)   launch_yolo; launch_iperf 5200 "$B8" "" sd8; launch_telem oaitun_ue1p3 ;;    # iperf/SD8, telem/SD3
  *) echo "bad mode"; exit 1 ;;
esac
echo "[$TAG] apps launched; sampling 1 Hz for ${DUR}s..."

docker exec ue python3 -c "
import time
ifs={'SD1':'oaitun_ue1','SD8':'oaitun_ue1p2','SD3':'oaitun_ue1p3'}
def rd(i,d): return int(open('/sys/class/net/%s/statistics/%s_bytes'%(i,d)).read())
prev={k:(rd(v,'tx'),rd(v,'rx')) for k,v in ifs.items()}
print('time_s,'+','.join('%s_UL,%s_DL'%(k,k) for k in ifs))
t0=time.time()
for i in range(1,$DUR+1):
    time.sleep(max(0,t0+i-time.time()))
    row=[str(i)]
    for k,v in ifs.items():
        tx,rx=rd(v,'tx'),rd(v,'rx'); ptx,prx=prev[k]
        row+=['%.3f'%((tx-ptx)*8/1e6),'%.3f'%((rx-prx)*8/1e6)]; prev[k]=(tx,rx)
    print(','.join(row),flush=True)
" > "/tmp/${TAG}_persec.csv" 2>&1
echo "[$TAG] -> /tmp/${TAG}_persec.csv ($(wc -l < /tmp/${TAG}_persec.csv) rows)"
# stash app-side artefacts under the tag too
docker exec ue sh -c "grep -h SUMMARY /tmp/telem_out.txt 2>/dev/null" > "/tmp/${TAG}_telem.txt" 2>/dev/null || true
for j in sd1 sd8 sd3; do docker exec ue sh -c "cat /tmp/iperf_$j.json 2>/dev/null" > "/tmp/${TAG}_iperf_$j.json" 2>/dev/null; done
