#!/usr/bin/env bash
# UDP capacity, 50 trials per N for OCUDU (user 2026-11-04: "extend them to 50 trials for 3, 5 and 7 slice UDPs ... all 3, then all 5,
# then all 7"; "keep updating the plot"). OAI: one trial per N only (user 2026-11-04 "I asked for 3, 5 and 7 1 trial"), run by hand
# (runs/oai-udp256/N<n>-t1), not by this script. Per N: OCUDU (all fixes, our UE) then OAI (paper gNB image + sweep48 conf, paper UE image),
# each on a single attach, both 256QAM (UECAP with pdsch/pusch-256QAM); Linux default tunnel queues (500). Plot: runs/u50-vs-oai.png (OCUDU blue, OAI red, UDP limit), redrawn
# after every N and every 20 min by vc2_u50_plot.sh.
W=$(cd "$(dirname "$0")" && pwd); cd $W
WAITPID=${WAITPID:-}; [ -n "$WAITPID" ] && while kill -0 $WAITPID 2>/dev/null; do sleep 10; done
upfq() { for u in s1 s8 s3 s4 s5 s6 s7; do docker exec vc2-upf-$u sh -c "for t in /sys/class/net/ogstun*; do ip link set \$(basename \$t) txqueuelen $1; done"; done; }
upfq 500
COMMON="SINGLE_ATTACH=1 UE_BUILD=$W/ue-bin-rlcfix GEN=$W/gen-ssb20 TRAFFIC=udp UDP_LEN=1472 UE_TUN_QLEN=500"
OAIUE=<registry>/oai-nr-ue-slicing:v2.1-tdm-cap8-b2xxfix
if [ "${INTERLEAVE:-0}" = 1 ]; then   # user 2026-11-05: "with 5 and 7 mix them up, do a trial of 5 then do a trial of 7": one attach per trial
  env $COMMON SINGLE_ATTACH=0 UECAP=$W/gen-256/uecap_ports1.xml GNB_IMG=ocuslice-zmq-x86:03d668be-lcg1-hint ./vc2_campaign.sh u50-ocudu "${NS:-5 7}" 50 2
  ./vc2_u50_plot.sh
else
for n in ${NS:-3 5 7}; do
  env $COMMON UECAP=$W/gen-256/uecap_ports1.xml GNB_IMG=ocuslice-zmq-x86:03d668be-lcg1-hint ./vc2_campaign.sh u50-ocudu "$n" 50 2
  ./vc2_u50_plot.sh
done
fi
upfq 10000   # back to the final50 (TCP) setting
echo "U50 DONE $(date)"
