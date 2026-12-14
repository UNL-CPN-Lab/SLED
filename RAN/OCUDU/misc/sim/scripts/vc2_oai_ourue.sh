#!/usr/bin/env bash
# OAI gNB (paper image oai-gnb-slicing:v2.2-pcellfix-e1ap8 + patch 0011 = -nomix, NO_MIXED_SLOT_DATA=1: no DLSCH in the mixed slot; credit-TDM as sweep48) + our UE (ue-bin-oairf = the GPUE CPU UE of the
# OCUDU runs, nr-uesoftmodem unchanged, librfsimulator.so with the OAI gNB's rfsim header), no data in the special slot
# (gen-oai-nosp), UDP 1472 B, 256QAM (UECAP), tunnel queues 500, one trial per N.
# User 2026-11-05: "after that I need you to do experiments with OAI with the UE improvements we have made"; "No data in special slot";
# "Our UE + OAI gNB". Starts when WAITPID (the u50 OCUDU driver, stopped at 07:00) has exited.
W=$(cd "$(dirname "$0")" && pwd); cd $W; R=$W/runs
WAITPID=${WAITPID:-}; [ -n "$WAITPID" ] && while kill -0 $WAITPID 2>/dev/null; do sleep 10; done
# never start while an OCUDU trial or campaign still runs (vc2_run.sh first stops every vc2-gnb/ue/br container)
while pgrep -f "vc2_run.sh u50-ocudu|vc2_campaign.sh u50-ocudu" > /dev/null; do sleep 10; done
log() { echo "[oai-ourue $(date +%T)] $*" | tee -a $R/oai-ourue/driver.log; }
mkdir -p $R/oai-ourue
upfq() { for u in s1 s8 s3 s4 s5 s6 s7; do docker exec vc2-upf-$u sh -c "for t in /sys/class/net/ogstun*; do ip link set \$(basename \$t) txqueuelen $1; done"; done; }
upfq 500
for n in ${NS:-3 5 7}; do
  tag=oai-ourue/N$n-t${TRIAL:-1}; [ -e $R/$tag ] && { log "$tag exists, skipped"; continue; }
  log "$tag start"
  GNB_KIND=oai GNB_IMG=oai-gnb-slicing:v2.2-pcellfix-e1ap8-nomix NO_MIXED_SLOT_DATA=1 OAI_GEN=$W/gen-oai-nosp GEN=$W/gen-ssb20 UE_BUILD=${OAI_UE_BUILD:-$W/ue-bin-oairf} \
    UECAP=$W/gen-256/uecap_ports1.xml TRAFFIC=udp UDP_LEN=1472 UE_TUN_QLEN=500 OFFER=${OFFER:-5} OFFER_DL=${OFFER_DL:-12} \
    ./vc2_run.sh $tag $n 240 240 > $R/$tag.stdout 2>&1; rc=$?
  python3 vc2_parse.py $R/$tag > $R/$tag.result.txt 2>&1
  log "$tag exit $rc: $(grep -E 'total per simulated' $R/$tag.result.txt | tr '\n' ' ')"
done
upfq 10000   # back to the final50 (TCP) setting
./vc2_u50_plot.sh
log "OAI DONE"
