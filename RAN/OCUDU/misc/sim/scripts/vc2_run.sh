#!/usr/bin/env bash
# OCUDU V-C2 (sensor scaling) in simulation on the workstation: OCUDU gNB (ZMQ radio, CPU L1, credit-TDM slicing) <-> IQ bridge <->
# OAI CPU UE (GPUE tree, rfsim), N = 3 / 5 / 7 slices, one saturating UDP iperf3 flow per slice, uplink then downlink.
#   vc2_run.sh TAG N [UL_SECONDS] [DL_SECONDS]          (defaults 240 / 240 wall seconds: the bridge simulation runs at ~0.5x real time
#   under load, so 240 s wall is ~120 s of simulated cell time; user decision 2026-10-29)
# Environment: GEN=gen (config dir from conf/mk_vc2_configs.py), TDM=1 (0 = slicing off, baseline), TRAFFIC=udp (tcp = one greedy iperf3 TCP
#   flow per slice, no rate limit, as the co-developer's OAI sweep48; 2026-11-02), OFFER=2.0 (UDP only: offered rate per slice
#   = OFFER x weight x CAPREF Mbit/s, CAPREF=60, at least 6), UDP_LEN=1400 (UDP payload bytes; 1472 fills a 1500 B IP packet), GNB_IMG, UE_BUILD (dir with nr-uesoftmodem + libs), UE_IMG (runtime image),
#   UE_GDB=1 (debug: run the UE under gdb, backtrace of all threads into out/ue.log on a crash; needs UE_IMG with gdb, 2026-11-02).
#   GNB_KIND=oai: the OAI gNB instead of OCUDU (user 2026-11-04 "run the n=3 run with OAI and UDP"): GNB_IMG = an oai-gnb-slicing image,
#   config gen-oai/gnb_N$N.conf + slice_policy_N$N.json (the paper's sweep48 files, SD and address adapted), rfsim server in the gNB at
#   10.79.0.21:4043, no bridge. The simulation clock comes from the gNB's "Frame.Slot F.0" lines (every 128 frames = 1.28 s simulated)
#   with docker log timestamps, written as bridge-style lines to out/bridge.log so vc2_parse.py works unchanged.
# Needs the core (./run_core.sh up). Leaves gnb.log, ue.log, bridge.log, iperf3 JSON, counters and meta.txt in runs/TAG/.
# CPU plan (32 threads, n and n+16 are siblings): bridge 1,17 | gNB 2-7,18-23 | UE 8-11,24-27 | traffic generators 0,16 |
#   core + UPFs + iperf3 servers 12-15,28-31 (start the core with CPUSET=12-15,28-31).
# Traffic generators run in their own container in the UE's network namespace, never inside the UE container (hard rule 5).
# Adapted 2026-10-29 from OAI-GPUE/archive/slicing-dgx/bridge/s2/s2_run.sh (DGX, 3 slices).
set -u
W=$(cd "$(dirname "$0")" && pwd)
TAG=${1:?tag}; N=${2:?N}; ULS=${3:-240}; DLS=${4:-240}
GEN=${GEN:-$W/gen}; TDM=${TDM:-1}; TRAFFIC=${TRAFFIC:-udp}; OFFER=${OFFER:-2.0}; CAPREF=${CAPREF:-60}
case $TRAFFIC in udp|tcp) ;; *) echo "TRAFFIC must be udp or tcp"; exit 1;; esac
GNB_IMG=${GNB_IMG:-ocuslice-zmq-x86:03d668be}
UE_BUILD=${UE_BUILD:?set UE_BUILD to the GPUE cpu build dir (nr-uesoftmodem and its libraries)}
UE_IMG=${UE_IMG:-safeue-ota:cu128-uhd48}; TOOLS_IMG=${TOOLS_IMG:-open5gs-docker:v2.0-tdm}
# CPU sets (defaults = the workstation plan above); another host sets its own (Anvil VM 2026-11-05, 16 vCPUs)
GEN_CPUS=${GEN_CPUS:-0,16}; BR_CPUS=${BR_CPUS:-1,17}; GNB_CPUS=${GNB_CPUS:-2-7,18-23}; UE_CPUS=${UE_CPUS:-8-11,24-27}
RUN=$W/runs/$TAG; [ -e "$RUN" ] && { echo "run dir $RUN exists, pick another tag"; exit 1; }
mkdir -p $RUN/out; chmod 777 $RUN/out
UIDGID="$(id -u):$(id -g)"
mapfile -t SL < $GEN/slices_N$N.tsv     # id name SD DNN subnet UPF weight tun
log() { echo "[vc2 $TAG $(date +%T)] $*" | tee -a $RUN/run.log; }
cleanup() { [ "${KIND:-}" = oai ] && docker logs -t vc2-gnb > $RUN/out/gnb_final.log 2>&1   # OAI logs only to docker: keep it when a pass fails
            docker stop -t 3 vc2-ue vc2-gnb vc2-br > /dev/null 2>&1; docker rm vc2-ue vc2-gnb vc2-br > /dev/null 2>&1;
            docker rm -f $(docker ps -aq --filter name=vc2-gen-) > /dev/null 2>&1; }
trap cleanup EXIT
cleanup
KIND=${GNB_KIND:-ocudu}
OAI_GEN=${OAI_GEN:-$W/gen-oai}   # OAI gNB configs; gen-oai-nosp = no data in the special slot (user 2026-11-05)
if [ $KIND = oai ]; then cp $OAI_GEN/gnb_N$N.conf $RUN/gnb.conf; cp $OAI_GEN/slice_policy_N$N.json $RUN/slice_policy.json; touch $RUN/gnb.yml
else cp $GEN/gnb_N$N.yml $RUN/gnb.yml; fi
cp $GEN/ue_N$N.conf $RUN/ue.conf; cp $GEN/slices_N$N.tsv $RUN/slices.tsv
# GNB_RLC_INFO=1: RLC log at info (every RLC PDU and every discarded SDU; large log, use for short diagnostic runs)
[ "${GNB_RLC_INFO:-0}" = 1 ] && sed -i 's/^  rlc_level: warning/  rlc_level: info/' $RUN/gnb.yml
# GNB_METRICS=1: the gNB logs RLC (DU) and PDCP (CU-UP) counters once a second (lost / discarded SDUs per bearer)
[ "${GNB_METRICS:-0}" = 1 ] && printf '\nmetrics:\n  enable_log: true\n  layers:\n    enable_rlc: true\n    enable_pdcp: true\n  periodicity:\n    du_report_period: 1000\n    cu_up_report_period: 1000\n' >> $RUN/gnb.yml
# UECAP=<file>: the UE advertises the capabilities in that XER file (OAI --uecap_file), e.g. 256QAM (pdsch-256QAM-FR1, pusch-256QAM)
[ -n "${UECAP:-}" ] && cp "$UECAP" $RUN/uecap.xml
if [ "$TDM" = 0 ]; then python3 - $RUN/gnb.yml <<'EOF'
import re, sys; p = sys.argv[1]; s = open(p).read()
s, k = re.subn(r"^\s+sched_cfg:\n\s+max_prb_policy_ratio: \d+.*\n", "", s, flags=re.M); open(p, "w").write(s); print("removed", k, "ratios")
EOF
fi
{ echo "tag $TAG N $N UL_S $ULS DL_S $DLS TDM $TDM OFFER $OFFER CAPREF $CAPREF TRAFFIC $TRAFFIC OFFER_DL ${OFFER_DL:-$OFFER} DL_FIRST ${DL_FIRST:-0}"; echo "gnb_img $GNB_IMG $(docker image inspect $GNB_IMG --format '{{.Id}}')";
  echo "ue_build $UE_BUILD md5 $(md5sum $UE_BUILD/nr-uesoftmodem | cut -d' ' -f1)"; echo "ue_img $UE_IMG uecap ${UECAP:-none} oai_ue_img ${OAI_UE_IMG:-none} oai_gen ${OAI_GEN#$W/} ue_docker_opts ${UE_DOCKER_OPTS:-none}"; echo "date_utc $(date -u -Is)"; echo "host $(hostname) cpus gen $GEN_CPUS br $BR_CPUS gnb $GNB_CPUS ue $UE_CPUS ue_rt ${UE_RT:+bundle}"
  echo "upf_tun_qlen $(for u in s1 s8 s3 s4 s5 s6 s7; do docker exec vc2-upf-$u sh -c 'cat /sys/class/net/ogstun*/tx_queue_len'; done | tr '\n' ' ')"; } > $RUN/meta.txt
ENVS=(); [ "$TDM" = 1 ] && ENVS+=(-e OCUDU_SLICE_TDM=1 -e OCUDU_SLICE_TDM_DL_FIXED_DEBIT=1)
if [ $KIND = oai ]; then
  log "start OAI gNB (N=$N, credit-TDM as sweep48: TDM_ROUND_ROBIN=1 MULTI_UE_FDM=0)"
  echo "bridge_start_utc $(date -u +%T.%N)" >> $RUN/windows.txt   # clock origin for out/bridge.log (written from the gNB log after the run)
  docker run -d --name vc2-gnb --network vc2-net --ip 10.79.0.21 --cpuset-cpus $GNB_CPUS --privileged --cap-add NET_ADMIN --cap-add SYS_NICE \
    --cap-add IPC_LOCK --ulimit memlock=-1 --ulimit rtprio=99 -e TZ=UTC -e RFSIMULATOR=server -e TDM_ROUND_ROBIN=1 -e FDM_ROUND_ROBIN=0 \
    -e MULTI_UE_FDM=0 -e MULTI_PDSCH_ENABLE=0 -e TDM_DBG=1 -e NS_TDM=0 -e INTER_UE_SLICE_SCHED=0 -e RFSIM_REALTIME=0 -e NO_MIXED_SLOT_DATA=${NO_MIXED_SLOT_DATA:-0} \
    -v $RUN/gnb.conf:/opt/oai-gnb/etc/gnb.conf:ro -v $RUN/slice_policy.json:/opt/oai-gnb/etc/slice_policy.json:ro \
    $GNB_IMG /root/openairinterface5g/cmake_targets/ran_build/build/nr-softmodem -O /opt/oai-gnb/etc/gnb.conf --rfsim --continuous-tx > /dev/null
  for i in $(seq 1 60); do docker logs vc2-gnb 2>&1 | grep -q "NGSetupResponse\|Received NG setup response" && break; sleep 1; done
  docker logs vc2-gnb 2>&1 | grep -q "NGSetupResponse\|Received NG setup response" && log "gNB connected to the AMF" || { log "gNB did not reach the AMF"; docker logs vc2-gnb 2>&1 | tail -8; exit 2; }
  docker exec vc2-gnb env | grep -E 'TDM|FDM|NS_TDM|INTER_UE' > $RUN/gnb_env.txt
  RFSRV=10.79.0.21; RFPORT=4043; UERF="-r 106 --numerology 1 --band 78 -C 3619200000 --ssb 516"
else
RFSRV=10.79.0.1; RFPORT=14043; UERF="-r 106 --numerology 1 --band 46 -C 5509980000 --ssb 706 -E"   # -E: 46.08 Msps, the ZMQ bridge rate (the OAI gNB runs 61.44 Msps, no -E)
log "start bridge + gNB (N=$N, TDM=$TDM)"
echo "bridge_start_utc $(date -u +%T.%N)" >> $RUN/windows.txt
docker run -d --name vc2-br --network host --cpuset-cpus $BR_CPUS --user $UIDGID -v $W/bin:/bridge:ro -v $RUN/out:/out --entrypoint bash $GNB_IMG \
  -c "exec /bridge/zmq_rfsim_bridge --gnb-tx tcp://127.0.0.1:12000 --gnb-rx tcp://*:12001 --port 14043 --bind 10.79.0.1 > /out/bridge.log 2>&1" > /dev/null
sleep 1
docker run -d --name vc2-gnb --network host --cpuset-cpus $GNB_CPUS --gpus all --cap-add SYS_NICE --ulimit rtprio=99 "${ENVS[@]}" \
  -v $RUN:/cfg:ro -v $RUN/out:/out $GNB_IMG bash -c "exec gnb -c /cfg/gnb.yml > /out/gnb_stdout.log 2>&1" > /dev/null
for i in $(seq 1 60); do grep -q "Connected to AMF\|NG Setup Procedure.*finished successfully" $RUN/out/gnb.log 2>/dev/null && break; sleep 1; done
grep -q "Connected to AMF\|NG Setup Procedure.*finished successfully" $RUN/out/gnb.log 2>/dev/null && log "gNB connected to the AMF" || { log "gNB did not reach the AMF"; tail -5 $RUN/out/gnb_stdout.log $RUN/out/gnb.log 2>/dev/null; exit 2; }
grep -a -m1 -i "credit-tdm" $RUN/out/gnb_stdout.log $RUN/out/gnb.log 2>/dev/null | sed 's/^/  /' | tee -a $RUN/run.log
docker exec vc2-gnb env | grep OCUDU_SLICE > $RUN/gnb_env.txt
fi
sleep 10
log "start UE"
GDB=; [ "${UE_GDB:-0}" = 1 ] && GDB="gdb -q -batch -ex 'handle SIGPIPE SIGUSR1 SIGUSR2 SIG34 SIG35 nostop noprint pass' -ex run -ex 'thread apply all bt' -ex bt --args"
if [ -n "${OAI_UE_IMG:-}" ]; then   # the paper's OAI UE image (its rfsim matches the OAI gNB image; our GPUE UE build does not)
  # UECAP set: the UE advertises those capabilities; with pdsch/pusch-256QAM in it the OAI gNB turns 256QAM on (force_256qam_off defaults to 0)
  # as sweep48: the image's nr-uesoftmodem under start-ue-s19.sh (waits for EXPECT_TUN tunnels, policy routing per PDU session)
  cp $W/gen-oai/ue_N$N.conf $RUN/ue.conf
  docker run -d --name vc2-ue --network vc2-net --ip 10.79.0.20 --cpuset-cpus $UE_CPUS --privileged --cap-add NET_ADMIN --cap-add SYS_NICE \
    --device /dev/net/tun --ulimit rtprio=99 -e TZ=UTC -e EXPECT_TUN=$N -e TUN_TIMEOUT=180 \
    -e USE_ADDITIONAL_OPTIONS="$UERF --rfsim --num-dl-actors 1 --num-ul-actors 1${UECAP:+ --uecap_file /opt/oai-nr-ue/etc/uecap.xml}" \
    ${UECAP:+-v $RUN/uecap.xml:/opt/oai-nr-ue/etc/uecap.xml:ro} -v $RUN/ue.conf:/opt/oai-nr-ue/etc/nr-ue.conf:ro -v $W/gen-oai/start-ue-s19.sh:/opt/oai-nr-ue/bin/start-ue.sh:ro -v $RUN/out:/out \
    --entrypoint bash $OAI_UE_IMG -c "cd /out && exec bash /opt/oai-nr-ue/bin/start-ue.sh > /out/ue.log 2>&1" > /dev/null
else
docker run -d --name vc2-ue --network vc2-net --ip 10.79.0.20 --cpuset-cpus $UE_CPUS ${UE_DOCKER_OPTS:-} --cap-add SYS_NICE --cap-add NET_ADMIN --device /dev/net/tun \
  ${GDB:+--cap-add SYS_PTRACE} --ulimit rtprio=99 ${UE_RT:-} -v $UE_BUILD:/ue:ro -v $RUN:/cfg:ro -v $RUN/out:/out --entrypoint bash $UE_IMG \
  -c "cd /out && export LD_LIBRARY_PATH=/ue:\$LD_LIBRARY_PATH && exec $GDB /ue/nr-uesoftmodem -O /cfg/ue.conf --rfsim $UERF --rfsimulator.[0].serveraddr $RFSRV --rfsimulator.[0].serverport $RFPORT ${UECAP:+--uecap_file /cfg/uecap.xml} > /out/ue.log 2>&1" > /dev/null
fi
ok=0
for i in $(seq 1 120); do
  n=$(docker exec vc2-ue ip -4 -o addr show 2>/dev/null | grep -c " oaitun_ue1")
  [ "$n" = "$N" ] && { ok=1; break; }
  docker ps --format '{{.Names}}' | grep -q '^vc2-ue$' || break
  sleep 2
done
if [ $ok != 1 ]; then log "UE got $n of $N tunnels"; sed "s/\x1b\[[0-9;]*m//g" $RUN/out/ue.log | tail -15; exit 3; fi
# UE tunnels: TX queue 10000 packets (TUN default 500). At 500 the UL queue toward nr-uesoftmodem overflowed under greedy TCP
# (oaitun tx_dropped = sender retransmits, 1213-1496 per 240 s on SL1, runs/rlcfix-N3); same fix as the UPF side (startup-upf.sh)
for t in $(docker exec vc2-ue ls /sys/class/net | grep oaitun); do
  docker run --rm --network container:vc2-ue --cap-add NET_ADMIN --entrypoint ip $TOOLS_IMG link set dev $t txqueuelen ${UE_TUN_QLEN:-10000}
done
log "UE tun txqueuelen: $(docker exec vc2-ue sh -c 'cat /sys/class/net/oaitun*/tx_queue_len' | tr '\n' ' ')"
declare -A UEIP
for l in "${SL[@]}"; do IFS=$'\t' read id nm sd dnn sub upf w tun <<< "$l"
  UEIP[$id]=$(docker exec vc2-ue ip -4 -o addr show $tun | awk '{print $4}' | cut -d/ -f1)
  r=$(docker run --rm --network container:vc2-ue --cpuset-cpus $GEN_CPUS --entrypoint ping $TOOLS_IMG -c 5 -i 0.3 -W 5 -I $tun $sub.0.1 2>&1 | grep -o '[0-9]* received')
  log "slice $id $nm SD$sd w$w $tun ${UEIP[$id]} ping: $r"
done
sed "s/\x1b\[[0-9;]*m//g" $RUN/out/ue.log | grep -a "Registered slice" | sort -u > $RUN/ue_slice_map.txt
cat $RUN/ue_slice_map.txt | sed 's/^.*\[SLICING\] /  /' | tee -a $RUN/run.log
upf_of() { case $1 in 10.79.0.11) echo s1;; 10.79.0.12) echo s8;; 10.79.0.13) echo s3;; 10.79.0.14) echo s4;; 10.79.0.15) echo s5;; 10.79.0.16) echo s6;; 10.79.0.17) echo s7;; esac; }
snap() {
  { echo "== $1 $(date -u +%T.%N)"
    for l in "${SL[@]}"; do IFS=$'\t' read id nm sd dnn sub upf w tun <<< "$l"; u=$(upf_of $upf); d=ogstun${u#s}; [ $u = s8 ] && d=ogstun2
      echo "UPF $u $d $(docker exec vc2-upf-$u sh -c "cat /sys/class/net/$d/statistics/rx_bytes /sys/class/net/$d/statistics/tx_bytes" | tr '\n' ' ') udp $(docker exec vc2-upf-$u grep '^Udp:' /proc/net/snmp | tail -n 1)"
      echo "UE $tun $(docker exec vc2-ue sh -c "cat /sys/class/net/$tun/statistics/tx_bytes /sys/class/net/$tun/statistics/rx_bytes /sys/class/net/$tun/statistics/tx_dropped" | tr '\n' ' ')"
    done
    echo "HOST udp $(grep '^Udp:' /proc/net/snmp | tail -n 1)"; } >> $RUN/counters.txt 2>&1; }
phase() { # NAME SECONDS REV
  local name=$1 secs=$2 rev=$3
  for l in "${SL[@]}"; do IFS=$'\t' read id nm sd dnn sub upf w tun <<< "$l"; u=$(upf_of $upf)
    docker exec vc2-upf-$u sh -c 'pkill iperf3; sleep 0.2; true'; docker exec -d vc2-upf-$u iperf3 -s -B $sub.0.1 -p 5201 -1
  done
  sleep 1
  # warm-up (test team, 2026-10-29): 3 s at 1 Mbit/s per slice wakes idle grants and absorbs the first-flow setup loss; then re-check
  # every slice with a ping right before the measured flows (a bearer can die within ~30 s). A dead slice fails the pass (exit 4).
  for l in "${SL[@]}"; do IFS=$'\t' read id nm sd dnn sub upf w tun <<< "$l"
    docker run --rm --network container:vc2-ue --cpuset-cpus $GEN_CPUS --entrypoint iperf3 $TOOLS_IMG -c $sub.0.1 -B ${UEIP[$id]} -p 5201 -u -b 1M -t 3 $rev > /dev/null 2>&1
    u=$(upf_of $upf); docker exec vc2-upf-$u sh -c 'pkill iperf3; sleep 0.2; true'; docker exec -d vc2-upf-$u iperf3 -s -B $sub.0.1 -p 5201 -1
  done
  dead=""
  for l in "${SL[@]}"; do IFS=$'\t' read id nm sd dnn sub upf w tun <<< "$l"
    r=$(docker run --rm --network container:vc2-ue --cpuset-cpus $GEN_CPUS --entrypoint ping $TOOLS_IMG -c 3 -i 0.3 -W 5 -I $tun $sub.0.1 2>&1 | grep -o '[0-9]* received' | cut -d' ' -f1)
    [ "${r:-0}" -gt 0 ] || dead="$dead $id"
  done
  [ -n "$dead" ] && { log "phase $name: slice(s)$dead do not answer ping before the flows; pass invalid"; echo "$name DEAD$dead" >> $RUN/windows.txt; exit 4; }
  sleep 1; snap ${name}_start
  log "phase $name ${secs}s start (UTC $(date -u +%T.%N | cut -c1-12))"; echo "$name start_utc $(date -u +%T.%N)" >> $RUN/windows.txt
  for l in "${SL[@]}"; do IFS=$'\t' read id nm sd dnn sub upf w tun <<< "$l"
    if [ $TRAFFIC = tcp ]; then rate=greedy; load=(); else
      off=$OFFER; [ $name = dl ] && off=${OFFER_DL:-$OFFER}   # OFFER_DL: DL offered factor (OAI rfsim runs ~3x faster than real time in DL)
      rate=$(python3 -c "print(max(6, round($off * $w / 100 * $CAPREF)))")M; load=(-u -b $rate -l ${UDP_LEN:-1400}); fi
    docker run -d --name vc2-gen-$id --network container:vc2-ue --cpuset-cpus $GEN_CPUS --user $UIDGID -v $RUN:/r --entrypoint iperf3 $TOOLS_IMG \
      -c $sub.0.1 -B ${UEIP[$id]} -p 5201 "${load[@]}" -t $secs -i 5 -J --get-server-output $rev --logfile /r/${name}_s$id.json > /dev/null
    echo "$name slice $id offered $rate $TRAFFIC" >> $RUN/windows.txt
  done
  # iperf3 -R clients can hang after the test waiting for the server's final report (pilot-N7): give each one secs + 60 s, then stop it
  for l in "${SL[@]}"; do IFS=$'\t' read id rest <<< "$l"
    timeout $((secs + 60)) docker wait vc2-gen-$id > /dev/null || { log "generator $id hung, stopped"; docker stop -t 2 vc2-gen-$id > /dev/null; }
    docker rm vc2-gen-$id > /dev/null; done
  echo "$name end_utc $(date -u +%T.%N)" >> $RUN/windows.txt
  snap ${name}_done; sleep 15; snap ${name}_plus15s
}
# PASS_PREFIX set: PASSES passes (UL + DL each) on this one attach (user 2026-11-04: "keep collecting results in a single attach").
# Pass k (k = FIRST_PASS, ...) gets its own run dir runs/${PASS_PREFIX}k holding only that pass's part of the gNB log, so
# vc2_parse.py works on it unchanged. PASS_HOOK <dir> runs after each pass; a non-zero exit (pass not counted) ends the attach (exit 5).
# At the end, the attach dir keeps only the gNB log up to the first pass (attach and RRC setup).
A=$RUN
[ $KIND = oai ] && docker logs -t vc2-gnb > $A/out/gnb.log 2>&1   # OAI logs to docker: the attach part of the log, for the per-pass split below
if [ -n "${PASS_PREFIX:-}" ]; then
  ATTACH_LOG_BYTES=$(stat -c %s $A/out/gnb.log)
  trap 'cleanup; head -c $ATTACH_LOG_BYTES $A/out/gnb.log > $A/out/gnb_attach.log && rm -f $A/out/gnb.log' EXIT
fi
for k in $(seq ${FIRST_PASS:-1} $(( ${FIRST_PASS:-1} + ${PASSES:-1} - 1 ))); do
  if [ -n "${PASS_PREFIX:-}" ]; then
    RUN=$W/runs/$PASS_PREFIX$k; mkdir -p $RUN/out
    cp $A/meta.txt $A/slices.tsv $A/ue_slice_map.txt $A/gnb.yml $A/ue.conf $RUN/
    sed -i "1s#^tag [^ ]*#tag $PASS_PREFIX$k#; 1s#\$# ATTACH $TAG#" $RUN/meta.txt
    grep '^bridge_start_utc' $A/windows.txt > $RUN/windows.txt
    off=$(stat -c %s $A/out/gnb.log)
    log "pass $k on attach $TAG"
  fi
  if [ "${DL_FIRST:-0}" = 1 ]; then   # OAI N=7 (2026-11-05): bearers stall above the MAC after the UL saturation phase; DL is measured first
    [ "$DLS" -gt 0 ] && phase dl $DLS "-R"
    phase ul $ULS ""
  else
    phase ul $ULS ""
    [ "$DLS" -gt 0 ] && phase dl $DLS "-R"
  fi
  if [ $KIND = oai ]; then   # gNB log with docker timestamps; simulation clock from the "Frame.Slot F.0" lines (every 128 frames)
    docker logs -t vc2-gnb > $A/out/gnb.log 2>&1   # whole log so far (attach dir); the per-pass part is cut out below
    python3 - $A/out/gnb.log $A/windows.txt > $A/out/bridge.log <<'EOF'
import re, sys
b0 = next(l.split()[1] for l in open(sys.argv[2]) if l.startswith("bridge_start_utc"))
hms = lambda x: int(x[:2]) * 3600 + int(x[3:5]) * 60 + float(x[6:])
t0 = hms(b0); last = None; frames = 0
for l in open(sys.argv[1], errors="replace"):
    m = re.match(r"\S*T(\d\d:\d\d:\d\d\.\d+)Z .*Frame\.Slot (\d+)\.0\b", l)
    if not m: continue
    f = int(m.group(2))
    if last is not None: frames += (f - last) % 1024
    last = f
    print("[bridge] wall %ds  sim: dl %.3fs ul %.3fs" % (int(hms(m.group(1)) - t0), frames * 0.01, frames * 0.01))
EOF
  fi
  docker ps --format '{{.Names}}' | grep -q '^vc2-gnb$' || log "WARNING: gNB container exited during the run"
  if [ -n "${PASS_PREFIX:-}" ]; then
    tail -c +$((off + 1)) $A/out/gnb.log > $RUN/out/gnb.log; cp $A/out/bridge.log $RUN/out/
  fi
  tail -n 3 $RUN/out/bridge.log | cut -c1-400 > $RUN/bridge_tail.txt
  log "done; parse with: python3 $W/vc2_parse.py $RUN"
  if [ -n "${PASS_PREFIX:-}" ]; then ${PASS_HOOK:-true} $RUN || { log "pass $k not counted, ending the attach"; exit 5; }; fi
done
