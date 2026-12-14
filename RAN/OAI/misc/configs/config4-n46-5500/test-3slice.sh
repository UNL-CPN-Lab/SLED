#!/usr/bin/env bash
# test-3slice.sh — 3-slice throughput test for config4-n46-5500 (n46 5.5 GHz, credit-TDM 60/30/10).
#
# TOPOLOGY (2026-08-11): gNB + core on the WORKSTATION (X300 3462542 @ 192.168.40.2),
#   UE on audrey (cse-ThinkPad-T14-Gen-5, machine-id 0f530247, X300 347D532).
#   audrey's mgmt IP drifts — pass UE_HOST= if it has moved again.
#
#   SD1 -> oaitun_ue1   10.45.0.2  <-> upf-s1 10.45.0.1  60%
#   SD8 -> oaitun_ue1p2 10.46.0.2  <-> upf-s8 10.46.0.1  30%
#   SD3 -> oaitun_ue1p3 10.47.0.2  <-> upf-s3 10.47.0.1  10%
#
# Greedy TCP, concurrent on all three slices, two separate passes (DL then UL) — the
# documented standard for this config. Greedy (not rate-limited) because per-slice ratios
# only appear under a BACKLOGGED bearer; rate-limited UDP under capacity reads as pure
# passthrough and shows no split (PREFLIGHT #1).
#
# ⚠ PREFLIGHT #3: greedy TCP has wedged this link before. The per-second capture is the
#   detector — a sustained drop to ~0 on any slice means the run is void, redo it.
#
# Preserves: cold-path warm in the RUN direction (#5), fresh single-session iperf3 server
# per pass (#6), tunnels resolved by SUBNET not device name (#8).
#
# Usage:  ./test-3slice.sh [DUR]        (default 30 s per pass)
#         UE_HOST=<ue-host> ./test-3slice.sh 60
set -u
DUR=${1:-30}
UE_HOST=${UE_HOST:?set UE_HOST}
UE_USER=${UE_USER:?set UE_USER}
: "${SSHPASS:?set SSHPASS in the environment (no password is stored in this repo)}"
export SSHPASS
SSHO="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10"
R=/home/workstation/Documents/RAN_Research/oai-slicing
OUT=${OUT:-$R/log/results/n46-3slice-$(date +%Y%m%d_%H%M%S)}
mkdir -p "$OUT"

ue(){ sshpass -e ssh $SSHO "$UE_USER@$UE_HOST" "$@"; }

# slice, tunnel, ue ip, upf container, upf ip, port, ratio
SLICES=(
  "SD1 oaitun_ue1   10.45.0.2 upf-s1 10.45.0.1 5201 60"
  "SD8 oaitun_ue1p2 10.46.0.2 upf-s8 10.46.0.1 5202 30"
  "SD3 oaitun_ue1p3 10.47.0.2 upf-s3 10.47.0.1 5203 10"
)

echo "###### n46 3-slice test | DUR=${DUR}s/pass | UE=$UE_USER@$UE_HOST | OUT=$OUT ######"

# ---- preflight: everything must be up BEFORE we measure -----------------------
echo "--- preflight ---"
for c in open5gs-5gc upf-s1 upf-s8 upf-s3 gnb; do
  printf "  %-12s %s\n" "$c" "$(docker ps --filter name=^${c}$ --format '{{.Status}}' | head -1)"
done
printf "  scheduler   %s\n" "$(docker exec gnb env 2>/dev/null | grep -E 'TDM_ROUND_ROBIN|FDM_ROUND_ROBIN' | tr '\n' ' ')"
NTUN=$(ue 'docker exec ue ip -o -4 addr 2>/dev/null | grep -c oaitun' 2>/dev/null | tr -dc 0-9)
printf "  UE tunnels  %s/3\n" "${NTUN:-0}"
[ "${NTUN:-0}" -ge 3 ] || { echo "  ABORT: need 3 tunnels"; exit 1; }
# resolve by subnet (#8) rather than trusting device order
ue 'docker exec ue ip -o -4 addr 2>/dev/null | grep oaitun' 2>/dev/null | awk '{print "    "$2" "$4}'

fresh_servers(){   # one single-session iperf3 server per slice, restarted each pass (#6)
  for s in "${SLICES[@]}"; do set -- $s
    docker exec "$4" pkill -9 -f "iperf3 -s -p $6" >/dev/null 2>&1
    docker exec -d "$4" sh -c "iperf3 -s -p $6 -B $5 --logfile /tmp/ip_$1.log" >/dev/null 2>&1
  done; sleep 3
}

capture(){         # 1 Hz per-tunnel byte counters on the UE -> the real delivered rate
  ue "docker exec ue python3 -c \"
import time
ifs={'SD1':'oaitun_ue1','SD8':'oaitun_ue1p2','SD3':'oaitun_ue1p3'}
def rd(i,d):
    try: return int(open('/sys/class/net/%s/statistics/%s_bytes'%(i,d)).read())
    except Exception: return 0
prev={k:(rd(v,'tx'),rd(v,'rx')) for k,v in ifs.items()}
print('time_s,'+','.join('%s_UL,%s_DL'%(k,k) for k in ifs),flush=True)
t0=time.time()
for i in range(1,$DUR+1):
    time.sleep(max(0,t0+i-time.time())); row=[str(i)]
    for k,v in ifs.items():
        tx,rx=rd(v,'tx'),rd(v,'rx'); ptx,prx=prev[k]
        row+=['%.2f'%((tx-ptx)*8/1e6),'%.2f'%((rx-prx)*8/1e6)]; prev[k]=(tx,rx)
    print(','.join(row),flush=True)
\"" > "$OUT/$1_persec.csv" 2>/dev/null &
}

run_pass(){        # $1 = tag (DL|UL), $2 = iperf direction flag ("-R" for DL)
  local tag="$1" dir="$2"
  echo "--- $tag pass (${DUR}s, greedy TCP, 3 slices concurrent) ---"
  fresh_servers
  for s in "${SLICES[@]}"; do set -- $s          # warm the RUN direction's cold path (#5)
    ue "timeout 8 docker exec ue iperf3 -c $5 -p $6 -B $3 $dir -t 3" >/dev/null 2>&1
  done
  fresh_servers                                   # discard warm sessions (#6)
  capture "$tag"
  for s in "${SLICES[@]}"; do set -- $s
    ue "docker exec -d ue sh -c 'iperf3 -c $5 -p $6 -B $3 $dir -C cubic -t $DUR -J > /tmp/ip_$1.json 2>&1'" >/dev/null 2>&1
  done
  wait; sleep 3
  for s in "${SLICES[@]}"; do set -- $s
    ue "docker exec ue cat /tmp/ip_$1.json"      > "$OUT/${tag}_iperf_$1.json" 2>/dev/null
    docker exec "$4" cat "/tmp/ip_$1.log"        > "$OUT/${tag}_iperfsrv_$1.txt" 2>/dev/null
    ue "docker exec ue pkill -9 iperf3" >/dev/null 2>&1
  done
}

run_pass DL "-R"
sleep 5
run_pass UL ""

# ---- RAN health after the run, and the gNB's own view -------------------------
{ echo "=== post-run ping, all slices ==="
  for s in "${SLICES[@]}"; do set -- $s
    echo "$1 $(ue "docker exec ue ping -c3 -W2 -I $2 $5" 2>/dev/null | grep -oE '[0-9]+% packet loss')"
  done
  echo; echo "=== gNB MAC stats (last) ==="
  docker logs --since 3m gnb 2>&1 | grep -E "UE [0-9a-f]{4}:" | tail -12
  echo; echo "=== RLF / LLLL ==="
  echo "RLF=$(docker logs --since 3m gnb 2>&1 | grep -ci 'RLF\|Removing UE') LLLL=$(docker logs --since 3m gnb 2>&1 | grep -c LLLL)"
} > "$OUT/ranhealth.txt" 2>&1

# ---- summary: the 60/30/10 check ----------------------------------------------
python3 - "$OUT" "$DUR" <<'PY' | tee "$OUT/SUMMARY.txt"
import csv,os,sys,statistics as st
OUT,DUR=sys.argv[1],int(sys.argv[2])
POLICY={'SD1':60,'SD8':30,'SD3':10}
def load(tag):
    f=os.path.join(OUT,"%s_persec.csv"%tag)
    if not os.path.exists(f): return []
    return [r for r in csv.DictReader(open(f)) if r.get('time_s','').isdigit()]
print("==== n46 3-slice, credit-TDM policy 60/30/10, greedy TCP, %ds/pass ===="%DUR)
for tag,col in (("DL","DL"),("UL","UL")):
    rows=[r for r in load(tag) if 5<=int(r['time_s'])<=DUR]   # drop 5 s ramp
    if not rows: print("  %s: NO DATA"%tag); continue
    m={k:st.mean(float(r['%s_%s'%(k,col)]) for r in rows) for k in POLICY}
    tot=sum(m.values())
    print("  %s pass:"%tag)
    for k in ('SD1','SD8','SD3'):
        share=100*m[k]/tot if tot else 0
        zeros=sum(1 for r in rows if float(r['%s_%s'%(k,col)])<0.5)
        print("    %-4s %7.2f Mbit/s   %5.1f%%  (policy %2d%%, delta %+5.1fpp)%s"
              %(k,m[k],share,POLICY[k],share-POLICY[k]," <-- %d sub-0.5 samples"%zeros if zeros else ""))
    print("    total %6.2f Mbit/s"%tot)
PY
echo "###### done -> $OUT ######"
