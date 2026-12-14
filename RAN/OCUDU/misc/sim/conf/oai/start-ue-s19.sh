#!/bin/bash
# start-ue-s19.sh -- set sweep19 (2026-10-14): COPY-AND-ADAPT of ours/core/start-ue.sh (MULTI_UE=0 path only: one nr-uesoftmodem,
# several PDU sessions). Changes, both needed for UP TO 7 PDU sessions per UE with UPLINK traffic:
#   1. instead of "first tunnel + 20 s", wait until EXPECT_TUN oaitun_ue* interfaces carry an IPv4 address (or TUN_TIMEOUT s),
#      so the policy routing is installed for EVERY session (ours/core/start-ue.sh misses sessions that attach after 20 s; their
#      UL would then leave through eth0 instead of the tunnel);
#   2. a light re-check loop (every 5 s) adds the per-tunnel table / rules for any tunnel IP that appears or changes later.
# Policy routing per tunnel (unchanged): table 9999-idx, "from <ip> lookup T" and "to <ip> lookup T", default dev <tun> in T.
set -u
UE_BIN=/opt/oai-nr-ue/bin/nr-uesoftmodem
UE_CONF=/opt/oai-nr-ue/etc/nr-ue.conf
EXPECT=${EXPECT_TUN:-1}
TIMEOUT=${TUN_TIMEOUT:-180}
echo "[start-ue-s19] single UE, multi-PDU-session; expecting $EXPECT tunnel(s) within ${TIMEOUT}s"
$UE_BIN -O $UE_CONF ${USE_ADDITIONAL_OPTIONS:-} &
UE_PID=$!
echo "[start-ue-s19] UE started with PID $UE_PID"
ntun() { ip -4 -o addr show 2>/dev/null | awk '$2 ~ /^oaitun_ue/' | wc -l; }
COUNT=0
until [ "$(ntun)" -ge "$EXPECT" ]; do
  sleep 1; COUNT=$((COUNT + 1))
  kill -0 $UE_PID 2>/dev/null || { echo "[start-ue-s19] ERROR: nr-uesoftmodem exited"; exit 1; }
  if [ $COUNT -ge "$TIMEOUT" ]; then echo "[start-ue-s19] WARNING: only $(ntun)/$EXPECT tunnel(s) after ${TIMEOUT}s - routing what exists"; break; fi
done
echo "[start-ue-s19] $(ntun) tunnel(s) with IPv4 after ${COUNT}s"
sleep 2
declare -A SEEN TBL
NEXT=0
route_all() {
  local iface ip table
  for iface in $(ip -o link show 2>/dev/null | awk -F': ' '/oaitun_ue/ {print $2}' | awk '{print $1}' | cut -d@ -f1 | sort -u); do
    ip=$(ip -4 addr show "$iface" 2>/dev/null | grep -oP 'inet \K[\d.]+')
    [ -n "$ip" ] || continue
    [ "${SEEN[$iface]:-}" = "$ip" ] && continue
    [ -n "${TBL[$iface]:-}" ] || { TBL[$iface]=$((9999 - NEXT)); NEXT=$((NEXT + 1)); }   # stable table per interface
    table=${TBL[$iface]}
    echo "[start-ue-s19] $iface: $ip -> table $table"
    ip rule del from "$ip" 2>/dev/null || true
    ip rule del to "$ip" 2>/dev/null || true
    ip route flush table "$table" 2>/dev/null || true
    ip route add default dev "$iface" table "$table"
    ip rule add from "$ip" lookup "$table"
    ip rule add to "$ip" lookup "$table"
    SEEN[$iface]=$ip
  done
}
route_all
ip rule show
echo "[start-ue-s19] Multi-slice UE ready! ($(ntun) tunnel(s) active)"
while kill -0 $UE_PID 2>/dev/null; do sleep 5; route_all; done
wait $UE_PID
