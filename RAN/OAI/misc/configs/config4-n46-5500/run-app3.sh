#!/bin/bash
# 3-app OTA test on config4: YOLO/SD1, telemetry/SD8, greedy iperf/SD3.
# Runs on the UE host (audrey); docker-execs into the 'ue' container for apps.
DUR="${1:-100}"
YOLO_PACE="${2:-9500}"
CP=10.55.0.10
B1=10.45.0.3   # SD1 (oaitun_ue1)   -> YOLO
B8=10.46.0.3   # SD8 (oaitun_ue1p2) -> iperf greedy  (SWAPPED: was telemetry)
B3=10.47.0.3   # SD3 (oaitun_ue1p3) -> telemetry     (SWAPPED: was iperf)

docker exec ue sh -c 'rm -f /tmp/telem.csv /tmp/iperf.json /tmp/ystream_*.log'

# --- launch apps (detached, inside ue) ---
docker exec -d ue sh -c "iperf3 -c $CP -p 5200 -B $B8 -t $DUR -J > /tmp/iperf.json 2>&1"
docker exec -d ue sh -c "python3 /tmp/telemetry_sender.py --host $CP --port 9000 --duration $DUR --interval-ms 20 --size 200 --csv /tmp/telem.csv --bind-dev oaitun_ue1p3 > /tmp/telem_out.txt 2>&1"
for s in 1 2 3 4; do
  base=$(( s * 100000000 ))
  docker exec -d ue sh -c "python3 /tmp/udp_yolo_sender.py /tmp/yolo_big --host $CP --port 9100 --limit 2814 --no-wait --pace-every 3 --pace-us $YOLO_PACE --image-id-start $base --bind-dev oaitun_ue1 > /tmp/ystream_$s.log 2>&1"
done
echo "launched: YOLO x4 (pace=$YOLO_PACE) on SD1, telemetry on SD8, iperf greedy on SD3"

# --- sample per-slice UL/DL at 1 Hz ---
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
" > /tmp/app3_percore.csv 2>&1
echo "sampling done"
