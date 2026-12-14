#!/usr/bin/env bash
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
# s2_pass.sh -- the morning tests for six_slice stage s2_iq_tel (IQ SD5 90 % + telemetry SD3 10 %).
# Self-contained: it does not need 30_harness.diff. Run on the workstation, from anywhere:
#
#   bash app_layer/rig/six_slice/s2_pass.sh check                  gates only, no traffic
#   DUR=120 bash app_layer/rig/six_slice/s2_pass.sh capacity <dir> 2 greedy TCP flows (SD5 5205, SD3 5203)
#   DUR=120 bash app_layer/rig/six_slice/s2_pass.sh apps <dir>     telemetry 50 Hz + the real IQ sender
#   IQ=0 DUR=120 bash app_layer/rig/six_slice/s2_pass.sh apps <dir> telemetry only (plain cap8, or iqsnap.enable 0:
#                                                              no ring exists, so there is nothing to send)
#
# Needs SSHPASS in the environment, exactly like ul_pass.sh (never stored here). UE host, user and repo path:
# UE_HOST, UE_USER, UE_REPO in app_layer/site.env.
#
# Delivered = UPF ogstun rx (post-RAN), divided by each generator's OWN duration (CLAUDE.md rule 2):
# telemetry's duration_s, the IQ sender's run_s, iperf3's seconds. A per-second UPF sampler also
# counts zero-byte seconds per slice ("stalled", plan 6.7), from t=5 s to DUR-5 s.
# Tunnels are found by UPF subnet (10.49 = SD5, 10.47 = SD3), not by name: the UE names its FIRST
# PDU session oaitun_ue1 whatever its id, so here IQ (id 5, listed first) is oaitun_ue1.
# Generators are pinned off the softmodem: iperf/telemetry on 8-13, the IQ sender pins itself to 14-19.
set -u
R=$(cd "$(dirname "$0")/../../.." && pwd)   # the repo root (this file is app_layer/<dir>/<dir>/)
cd "$R"
. "$R/app_layer/common/site_env.sh"; site_need UE_HOST UE_USER UE_REPO
MODE=${1:-}; D=${2:-}
case "$MODE" in
  check) D=${D:-log/results/s2_check-$(date +%Y%m%d-%H%M%S)} ;;
  capacity|apps) [ -n "$D" ] || { echo "usage: $0 check | capacity <outdir> | apps <outdir>"; exit 2; } ;;
  *) echo "usage: $0 check | capacity <outdir> | apps <outdir>"; exit 2 ;;
esac
: "${SSHPASS:?set SSHPASS in the environment, as for ul_pass.sh}"
export SSHPASS
SSHO="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4"
A=$UE_HOST
U=$UE_USER
DUR=${DUR:-120}
CP=10.55.0.10
IQ=${IQ:-1}
IQ_UE_DIR=${IQ_UE_DIR:-$UE_REPO/app_layer/apps/iq_streaming}   # iq_slice synced to the UE host
IQ_SENDER_ARGS=${IQ_SENDER_ARGS:-}   # extra iq_sender.py args, e.g. "--latest --inflight 2" (2026-10-01)
IQ_SERVER_ARGS=${IQ_SERVER_ARGS:-}   # extra iq_server.py args, e.g. "--max-pairs 20000 --max-bytes 8589934592"
POL=configs/config4-n46-5500/slice_policy.json
mkdir -p "$D"
ue(){ sshpass -e ssh $SSHO "$U@$A" "$@"; }
log(){ echo "[$(date +%H:%M:%S)] $*" | tee -a "$D/pass.log"; }
# slice: name upf ogstun subnet capacity-port
S5="SD5 upf-s5 ogstun5 10.49. 5205"
S3="SD3 upf-s3 ogstun3 10.47. 5203"
rx(){ docker exec "$1" cat /sys/class/net/"$2"/statistics/rx_bytes 2>/dev/null || echo 0; }

# ---------------------------------------------------------------- gates (every mode)
FAIL=0
gate(){ if [ "$1" = ok ]; then log "  GATE ok   $2"; else log "  GATE FAIL $2"; FAIL=1; fi; }
log "=== s2_pass $MODE -> $D (dur ${DUR}s)"
POLICY=$(python3 -c "import json;d=json.load(open('$POL'));print([(e.get('sd'),e['max_ratio']) for e in d['rrmPolicyRatio']])")
log "policy: $POLICY"
python3 -c "
import json,sys
r=[e for e in json.load(open('$POL'))['rrmPolicyRatio'] if 'sd' in e]
sys.exit(0 if [e['sd'] for e in r]==[5,3] else 1)" && gate ok "policy rows SD5, SD3 (in this order)" || gate fail "policy is not the s2_iq_tel set: $POLICY"
TDM=$(docker exec gnb env 2>/dev/null | grep -E '^TDM_ROUND_ROBIN=' || echo "TDM_ROUND_ROBIN=?")
[ "$TDM" = TDM_ROUND_ROBIN=1 ] && gate ok "$TDM" || gate fail "$TDM (credit-TDM must be on)"
# the block after the LAST gNB start only (earlier starts are still in the log)
# 2026-10-01: the gNB logs ~1M lines per hour, so 20000 lines lost the init block after ~15 min. Read deeper
# (--tail is fast: ~4 s for 1M lines) and keep, in ONE pass, only the gate-relevant lines after the last init.
GL=$(docker logs gnb --tail "${GNB_LOG_TAIL:-1000000}" 2>&1 | awk '
  /Slice initialization complete/ {k=0}
  /Slice initialization complete|Updated slice|Bearer Context Setup/ {keep[++k]=$0}
  END {for (i=1; i<=k; i++) print keep[i]}')
INIT=$(grep -a 'Slice initialization complete' <<<"$GL" | tail -1)
grep -q 'Slice initialization complete: 4 slices configured' <<<"$INIT" \
  && gate ok "gNB: '$INIT'" || gate fail "gNB init line '${INIT:-none}', expected 4 slices configured"
UPD=$(grep -ac 'Updated slice' <<<"$GL")
[ "$UPD" -eq 3 ] && gate ok "gNB: 3 'Updated slice' lines since the last start" || gate fail "gNB: $UPD 'Updated slice' lines since the last start, expected 3"
grep -a 'Updated slice' <<<"$GL" | sed 's/^/    /' | tee -a "$D/pass.log" >/dev/null
BCS=$(grep -aoE 'Bearer Context Setup: PDU Session ID=[0-9]+, incoming TEID=0x[0-9a-f]+, Addr=[0-9.]+' <<<"$GL")
echo "$BCS" | sed 's/^/    /' >> "$D/pass.log"
grep -q 'PDU Session ID=5, .*Addr=10.55.0.15' <<<"$BCS" && gate ok "DRB: PDU session 5 -> upf-s5 10.55.0.15" || gate fail "no 'PDU Session ID=5 ... Addr=10.55.0.15' since the last gNB start"
grep -q 'PDU Session ID=3, .*Addr=10.55.0.13' <<<"$BCS" && gate ok "DRB: PDU session 3 -> upf-s3 10.55.0.13" || gate fail "no 'PDU Session ID=3 ... Addr=10.55.0.13' since the last gNB start"
UA=$(ue 'ip -o -4 addr' 2>/dev/null | tr -d '\r')
NT=$(awk '$2 ~ /^oaitun/' <<<"$UA" | grep -c .)
dev_of(){ awk -v p="$1" '$2 ~ /^oaitun/ && index($4,p)==1 {print $2; exit}' <<<"$UA"; }
ip_of(){ awk -v p="$1" '$2 ~ /^oaitun/ && index($4,p)==1 {split($4,a,"/"); print a[1]; exit}' <<<"$UA"; }
IQ_DEV=$(dev_of 10.49.); TEL_DEV=$(dev_of 10.47.)
[ "$NT" -eq 2 ] && gate ok "UE: exactly 2 tunnels" || gate fail "UE: $NT tunnels, expected exactly 2"
[ -n "$IQ_DEV" ] && gate ok "UE: SD5 on $IQ_DEV $(ip_of 10.49.)" || gate fail "UE: no tunnel in 10.49.x.x (SD5)"
[ -n "$TEL_DEV" ] && gate ok "UE: SD3 on $TEL_DEV $(ip_of 10.47.)" || gate fail "UE: no tunnel in 10.47.x.x (SD3)"
REG=$(ue 'docker logs --tail 200000 ue 2>&1 | grep -a "Registered slice" | tail -2' 2>/dev/null | tr -d '\r')
echo "$REG" | sed 's/^/    /' >> "$D/pass.log"
grep -q 'total=2' <<<"$(tail -1 <<<"$REG")" && grep -q 'w=90' <<<"$REG" && grep -q 'w=10' <<<"$REG" \
  && gate ok "UE: Registered slice ... total=2 (w=90, w=10)" || gate fail "UE: expected 'Registered slice ... total=2' with w=90 and w=10, got: $(tr '\n' '|' <<<"$REG")"
log "gates: $([ "$FAIL" = 0 ] && echo ALL OK || echo FAILED)"
[ "$MODE" = check ] && exit "$FAIL"
[ "$FAIL" = 0 ] || [ "${FORCE:-0}" = 1 ] || { log "ABORT: gates failed (FORCE=1 to run anyway)"; exit 1; }

# ---------------------------------------------------------------- per-second UPF sampler
sampler(){ local t=0 a b; echo "t,SD5_rx,SD3_rx" > "$D/upf_persec.csv"
  while [ "$t" -le $((DUR + 15)) ]; do a=$(rx upf-s5 ogstun5); b=$(rx upf-s3 ogstun3)
    echo "$t,$a,$b" >> "$D/upf_persec.csv"; sleep 1; t=$((t + 1)); done; }
stalled(){ python3 - "$D/upf_persec.csv" "$DUR" <<'PY'
import csv, sys
rows = list(csv.DictReader(open(sys.argv[1]))); dur = int(sys.argv[2])
out = []
for k in ("SD5_rx", "SD3_rx"):
    d = [int(b[k]) - int(a[k]) for a, b in zip(rows, rows[1:])]
    win = d[5:max(5, dur - 5)]
    out.append("%s: %d zero-byte seconds of %d (t=5..%d s)" % (k[:3], sum(1 for x in win if x <= 0), len(win), dur - 5))
print("stalled " + "; ".join(out))
PY
}
TS="taskset -c 8-13"

if [ "$MODE" = capacity ]; then
  # ------------------------------------------------------------ 2 greedy TCP flows
  docker exec open5gs-5gc sh -c 'pkill -9 iperf3 2>/dev/null; sleep 1;
    for p in 5205 5203; do (iperf3 -s -p $p --logfile /tmp/ip$p.log >/dev/null 2>&1 &); done; sleep 2' 2>/dev/null
  b5=$(rx upf-s5 ogstun5); b3=$(rx upf-s3 ogstun3); W0=$(date +%s)
  sampler & SP=$!
  log "launching 2 greedy TCP flows for ${DUR}s (SD5 $IQ_DEV:5205, SD3 $TEL_DEV:5203)"
  ue "pkill -9 '[i]perf3' 2>/dev/null; rm -f /tmp/cap_SD5.json /tmp/cap_SD3.json; sleep 1
      TS=''; [ \$(nproc) -ge 14 ] && TS='$TS'
      nohup \$TS iperf3 -c $CP -p 5205 -B $(ip_of 10.49.) -C cubic -t $DUR -J > /tmp/cap_SD5.json 2>&1 &
      nohup \$TS iperf3 -c $CP -p 5203 -B $(ip_of 10.47.) -C cubic -t $DUR -J > /tmp/cap_SD3.json 2>&1 &
      sleep $((DUR + 8))" >/dev/null 2>&1
  a5=$(rx upf-s5 ogstun5); a3=$(rx upf-s3 ogstun3); EL=$(( $(date +%s) - W0 ))
  wait "$SP" 2>/dev/null
  for s in SD5 SD3; do sshpass -e scp $SSHO "$U@$A:/tmp/cap_$s.json" "$D/iperf_$s.json" >/dev/null 2>&1; done
  echo "dir=up window_s=$EL SD5_bytes=$((a5-b5)) SD3_bytes=$((a3-b3))" > "$D/upf_delivered.txt"
  python3 - "$D" "$((a5-b5))" "$((a3-b3))" "$EL" <<'PY' | tee -a "$D/pass.log"
import json, os, sys
d, b5, b3, el = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
def secs(n):
    try: return float(json.load(open(os.path.join(d, "iperf_%s.json" % n)))["end"]["sum_received"]["seconds"])
    except Exception: return None
rows = [("SD5 IQ", b5, secs("SD5"), 90), ("SD3 telem", b3, secs("SD3"), 10)]
mb = [b * 8 / (s or el) / 1e6 for _, b, s, _ in rows]; tot = sum(mb)
print("\n=== s2 UL CAPACITY (2 greedy flows; delivered = upf rx / iperf seconds) ===")
for (n, b, s, w), m in zip(rows, mb):
    sh = m / tot * 100 if tot else 0
    print("%-10s %8.2f Mb/s  share %5.1f%%  target %3d%%  delta %+6.1f pp  (%s)" % (n, m, sh, w, sh - w,
          "%.1f s" % s if s else "window %d s" % el))
print("TOTAL      %8.2f Mb/s  <-- UL capacity at 90/10" % tot)
PY
  stalled | tee -a "$D/pass.log"
  docker logs gnb --tail 600 2>&1 | grep -aE 'ulsch_rounds|dlsch_rounds' | tail -4 > "$D/gnb_stats.txt"
  log "done -> $D"; exit 0
fi

# -------------------------------------------------------------- apps: telemetry + real IQ
docker stop -t 5 tel-srv >/dev/null 2>&1; docker rm -f tel-srv >/dev/null 2>&1
docker run -d --name tel-srv --network container:open5gs-5gc telemetry-server:latest \
  sh -c 'mkdir -p /app/log && exec python3 -u /app/server.py' >/dev/null 2>&1
[ "$IQ" = 1 ] && bash app_layer/apps/iq_streaming/server/run_iq_server.sh start $IQ_SERVER_ARGS 2>&1 | tee -a "$D/pass.log"
sleep 3
b5=$(rx upf-s5 ogstun5); b3=$(rx upf-s3 ogstun3); W0=$(date +%s)
sampler & SP=$!
log "running ${DUR}s: telemetry 50 Hz on $TEL_DEV$([ "$IQ" = 1 ] && echo ", IQ sender on $IQ_DEV ($IQ_UE_DIR)" || echo ", no IQ sender (IQ=0)")"
timeout $((DUR + 90)) sshpass -e ssh $SSHO "$U@$A" "
  rm -f /tmp/rm_tel.txt /tmp/rm_iq.txt
  TS=''; [ \$(nproc) -ge 14 ] && TS='$TS'
  \$TS nice -n 5 python3 /tmp/robot_telemetry_sender.py --rate-hz 50 --duration $DUR \
      --host $CP --port 9000 --bind-dev $TEL_DEV --tag telem > /tmp/rm_tel.txt 2>&1 &
  [ $IQ = 1 ] && ( cd $IQ_UE_DIR/client && bash ./run_iq_sender.sh $DUR --tunnel $IQ_DEV $IQ_SENDER_ARGS ) > /tmp/rm_iq.txt 2>&1 &
  wait" >/dev/null 2>&1 || log "  generators timed out or failed - killing stragglers"
ue 'pkill -9 -f "robot_[t]elemetry"; pkill -f "iq_[s]ender.py"' >/dev/null 2>&1
a5=$(rx upf-s5 ogstun5); a3=$(rx upf-s3 ogstun3); EL=$(( $(date +%s) - W0 ))
wait "$SP" 2>/dev/null
for f in rm_tel.txt rm_iq.txt; do sshpass -e scp $SSHO "$U@$A:/tmp/$f" "$D/${f#rm_}" >/dev/null 2>&1; done
[ "$IQ" = 1 ] && bash app_layer/apps/iq_streaming/server/run_iq_server.sh stop 2>&1 | tee -a "$D/pass.log"   # SIGTERM -> its SUMMARY
docker stop -t 5 tel-srv >/dev/null 2>&1; docker logs tel-srv > "$D/telsrv.txt" 2>&1
echo "dir=up window_s=$EL SD5_bytes=$((a5-b5)) SD3_bytes=$((a3-b3))" > "$D/upf_delivered.txt"
python3 - "$D" "$((a5-b5))" "$((a3-b3))" "$EL" <<'PY' | tee -a "$D/pass.log"
import os, re, sys
d, b5, b3, el = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
def rd(n):
    p = os.path.join(d, n)
    return open(p, errors="replace").read() if os.path.exists(p) else ""
iq, tel = rd("iq.txt"), rd("tel.txt")
m = re.search(r"SUMMARY iq_sender (.*)", iq)
kv = dict(re.findall(r"(\w+)=(\S+)", m.group(1))) if m else {}
iq_s = float(kv.get("run_s", 0) or 0) or None
mt = re.search(r'"duration_s": ([0-9.]+)', tel); tel_s = float(mt.group(1)) if mt else None
print("\n=== s2 apps pass (delivered = upf ogstun rx / the generator's own duration) ===")
print("SD5 IQ     %8.3f Mb/s  (%d B over %s)" % (b5 * 8 / (iq_s or el) / 1e6, b5, "run_s %.1f" % iq_s if iq_s else "window %d s" % el))
print("SD3 telem  %8.3f Mb/s  (%d B over %s)" % (b3 * 8 / (tel_s or el) / 1e6, b3, "duration_s %.1f" % tel_s if tel_s else "window %d s" % el))
if kv:
    print("IQ sender: " + " ".join("%s=%s" % (k, kv.get(k, "?")) for k in
          ("published", "sent", "acked", "lost", "torn", "aborted", "reconnects", "payload_mbit_s", "tunnel_ip", "ue_state")))
    if kv.get("mode") == "latest":
        print("IQ latest-first: " + " ".join("%s=%s" % (k, kv.get(k, "?")) for k in
              ("skipped", "sent_per_s", "age_send_ms_p50", "age_send_ms_p95", "age_ack_ms_p50", "age_ack_ms_p95",
               "age_ack_ms_max", "copy_us_max")))
else:
    print("IQ sender: no SUMMARY line in iq.txt")
for k in ("loss_pct", "p50", "p95"):
    mm = re.search(r'"%s": ([0-9.]+)' % k, tel)
    if mm:
        print("telemetry %s = %s" % (k, mm.group(1)))
PY
stalled | tee -a "$D/pass.log"
docker logs gnb --tail 600 2>&1 | grep -aE 'ulsch_rounds|dlsch_rounds' | tail -4 > "$D/gnb_stats.txt"
log "done -> $D"
