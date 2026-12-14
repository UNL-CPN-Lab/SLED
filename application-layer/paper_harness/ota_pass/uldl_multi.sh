#!/usr/bin/env bash
# uldl_multi.sh — UE-side launcher for one OTA pass: N camera streams + greedy iperf3 + telemetry.
#
# RECONSTRUCTED 2026-08-25. The original lived only in audrey:/tmp and was lost when the
# UE container was recreated (OUTDOOR_CHECKLIST assumed it "persists since 08-12"). It is
# committed here so a wiped /tmp can never cost a session again; ul_pass.sh / dl_pass.sh
# stage it to audrey:/tmp/uldl_multi.sh and invoke it over ssh.
#
# Runs ON THE audrey HOST, not inside the ue container: the container is network_mode:host
# so oaitun_* are visible here, and `docker exec` traffic into the softmodem's container
# starves it and collapses the uplink (CLAUDE.md rule 5). Generators are pinned off the
# softmodem's cores for the same reason.
#
# Env: DUR (s) · PACE (us per chunk) · CAM_STREAMS (N) · IPERF_DIR ('' = UL, '-R' = DL)
#      POOL (image dir, default /tmp/yolo_pool) · GEN_CPUS (default 8-13)
#      SINGLE_BEARER (default 0). 1 = the UE holds ONE PDU session (the NetworkSlicing
#      "no slicing" arm): all three apps share oaitun_ue1, and the per-second sampler records
#      that one tunnel as 'all' (per-app rates then come from the app receivers, see
#      finalpaper/NetworkSlicing/config1/scripts/ns_delivered.py). 0 = unchanged behaviour.
# Writes the /tmp/rm_* artifacts that ul_pass.sh / dl_pass.sh scp back.
set -u

DUR=${DUR:-120}
PACE=${PACE:-675}
CAM_STREAMS=${CAM_STREAMS:-2}
IPERF_DIR=${IPERF_DIR:-}
POOL=${POOL:-/tmp/yolo_pool}
CP=${CP:-10.55.0.10}
GEN_CPUS=${GEN_CPUS:-8-13}
SINGLE_BEARER=${SINGLE_BEARER:-0}
IPERF_P=${IPERF_P:-1}   # parallel TCP streams for the bulk app (FixedLoad_NS_SS_OTA uses 4; 0 = no bulk app; default 1 = unchanged)

# pin generators away from the softmodem (cores 0-7) when the host is wide enough
if [ "$(nproc)" -ge 14 ]; then TS="taskset -c $GEN_CPUS"; else TS=""; fi

ip_of(){ ip -o -4 addr show "$1" 2>/dev/null | awk '{split($4,a,"/");print a[1]}'; }

B1=$(ip_of oaitun_ue1); B8=$(ip_of oaitun_ue1p2); B3=$(ip_of oaitun_ue1p3); TEL_DEV=oaitun_ue1p3
if [ "$SINGLE_BEARER" = 1 ]; then
  # one bearer: every app rides the only tunnel
  [ -n "$B1" ] || { echo "ABORT: single-bearer mode but no oaitun_ue1 ip"; exit 1; }
  B8=$B1; B3=$B1; TEL_DEV=oaitun_ue1
fi
[ -n "$B1" ] && [ -n "$B8" ] && [ -n "$B3" ] || { echo "ABORT: missing tunnel ip (cam=$B1 iperf=$B8 telem=$B3)"; exit 1; }
echo "[uldl_multi] dur=${DUR}s pace=${PACE}us streams=${CAM_STREAMS} iperf_p=${IPERF_P} dir='${IPERF_DIR:-UL}' single_bearer=$SINGLE_BEARER cam=$B1 iperf=$B8 telem=$B3"

rm -f /tmp/rm_*
pkill -9 -f udp_yolo_sender.py 2>/dev/null
pkill -9 -f robot_telemetry_sender.py 2>/dev/null
pkill -9 iperf3 2>/dev/null
sleep 1

# --- SD8: greedy TCP. --get-server-output captures the sender-side stats in -R mode,
#     where the *server* is the sender (the hero DL runs lost their iperf RTT this way).
if [ "$IPERF_P" -gt 0 ]; then   # IPERF_P=0: no bulk app (a control pass)
$TS iperf3 -c "$CP" -p 5200 -B "$B8" $IPERF_DIR -P "$IPERF_P" -C cubic -t "$DUR" -J --get-server-output \
    > /tmp/rm_ip.json 2>&1 &
fi

# --- SD3: telemetry, 50 Hz
# --csv: one row per telemetry packet (seq, t_send_ns, t_local_recv_ns, size_back, lost), i.e. RTT, loss
# and echo arrival SECOND BY SECOND. Needed to see what a shared RLC queue does to telemetry over time
# (NetworkSlicing config1); it only adds a file, the measurement itself is unchanged.
$TS nice -n 5 python3 /tmp/robot_telemetry_sender.py --rate-hz 50 --duration "$DUR" \
    --host "$CP" --port 9000 --bind-dev "$TEL_DEV" --tag telem --csv /tmp/rm_tel.csv > /tmp/rm_tel.txt 2>&1 &

# --- SD1: N camera streams (fire-and-forget, annotated replies come back on the same slice)
for i in $(seq 1 "$CAM_STREAMS"); do
  $TS nice -n 10 timeout -s TERM $((DUR + 3)) python3 /tmp/udp_yolo_sender.py "$POOL" \
      --host "$CP" --port 9100 --limit 400000 --no-wait --recv-dl \
      --pace-every 1 --pace-us "$PACE" --bind-dev oaitun_ue1 --tag "cam$i" \
      --csv "/tmp/rm_cam$i.csv" --json-out "/tmp/rm_cam$i.json" > "/tmp/rm_cam$i.log" 2>&1 &
done

# --- per-second per-slice counters (tun tx/rx = OFFERED on the up side; delivered comes
#     from the UPF ogstun counters on the BS side -- see finalpaper/scripts/delivered.py)
python3 - "$DUR" "$SINGLE_BEARER" > /tmp/rm_persec.csv 2>&1 <<'PY' &
import sys, time
DUR = int(sys.argv[1])
ifs = ({'all': 'oaitun_ue1'} if sys.argv[2] == '1' else
       {'cam': 'oaitun_ue1', 'iperf': 'oaitun_ue1p2', 'telem': 'oaitun_ue1p3'})
def rd(i, d):
    try:
        return int(open('/sys/class/net/%s/statistics/%s_bytes' % (i, d)).read())
    except Exception:
        return 0
prev = {k: (rd(v, 'tx'), rd(v, 'rx')) for k, v in ifs.items()}
print('time_s,' + ','.join('%s_UL,%s_DL' % (k, k) for k in ifs), flush=True)
t0 = time.time()
for i in range(1, DUR + 1):
    time.sleep(max(0, t0 + i - time.time()))
    row = [str(i)]
    for k, v in ifs.items():
        tx, rx = rd(v, 'tx'), rd(v, 'rx')
        ptx, prx = prev[k]
        row += ['%.2f' % ((tx - ptx) * 8 / 1e6), '%.2f' % ((rx - prx) * 8 / 1e6)]
        prev[k] = (tx, rx)
    print(','.join(row), flush=True)
PY

wait
echo "[uldl_multi] done: $(ls /tmp/rm_* 2>/dev/null | wc -l) artifacts"
