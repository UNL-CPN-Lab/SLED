#!/bin/bash
# Multi-slice UE startup with policy routing setup.
#
# Modes:
#   MULTI_UE=0 (default) — single nr-uesoftmodem instance, multiple PDU sessions
#                         per UE (legacy multi-slice on 1 UE; v5.0.0 byte-budget).
#   MULTI_UE=1           — 3 logical UEs in one process via --num-ues 3, one PDU
#                         session per UE on a distinct slice (v8.0.0 multi-UE FDM).
#
# In multi-UE mode, the gNB sees three distinct UEs/RNTIs and can FDM their
# PDSCHs on disjoint PRB ranges in the same slot.

set -u

UE_BIN=/opt/oai-nr-ue/bin/nr-uesoftmodem
TIMEOUT=600     # was 120: too short for RF bring-up debugging - it KILLS the softmodem if no tunnel appears (PREFLIGHT #49). Raise further (3600) when chasing an RF fault.

if [ "${MULTI_UE:-0}" = "1" ]; then
    echo "[start-ue] MULTI_UE=1 — starting 3-UE rfsim process for v8.0.0 FDM"
    UE_CONF=/opt/oai-nr-ue/etc/nr-ue.multiue.conf
    NUM_UES=3
    # Note: do NOT pass -E here. The legacy single-UE setup uses full sample rate
    # (61.44 MHz) to match the gNB; threequarter_fs would cause a sample-rate
    # mismatch and "synch Failed" loops.
    EXTRA_ARGS="--num-ues $NUM_UES"
else
    echo "[start-ue] MULTI_UE=0 (default) — single UE, multi-PDU-session"
    UE_CONF=/opt/oai-nr-ue/etc/nr-ue.conf
    NUM_UES=1
    EXTRA_ARGS=""
fi

$UE_BIN -O $UE_CONF $EXTRA_ARGS ${USE_ADDITIONAL_OPTIONS:-} &
UE_PID=$!
echo "[start-ue] UE started with PID $UE_PID (conf=$UE_CONF, num_ues=$NUM_UES)"

# Wait until at least one tunnel comes up
echo "[start-ue] Waiting for any oaitun_ue* interface..."
COUNT=0
while true; do
    if ip -o link show 2>/dev/null | grep -q "oaitun_ue"; then
        echo "[start-ue] At least one tunnel is up."
        break
    fi
    sleep 1
    COUNT=$((COUNT + 1))
    if [ $COUNT -ge $TIMEOUT ]; then
        echo "[start-ue] ERROR: no tunnel came up within ${TIMEOUT}s"
        wait $UE_PID
        exit 1
    fi
done

# Allow time for additional PDU sessions / additional UEs to attach.
echo "[start-ue] Waiting 20s for additional sessions/UEs..."
sleep 20

# Discover all oaitun_ue* interfaces and configure policy routing per IP.
# This handles both modes:
#   single-UE 3-PDU-session: oaitun_ue1, oaitun_ue1p2, oaitun_ue1p3
#   multi-UE 1-PDU-session : oaitun_ue1, oaitun_ue2, oaitun_ue3 (or with p suffix)
echo "[start-ue] Discovering tunnels..."
TUNNELS=()
for iface in $(ip -o link show 2>/dev/null | awk -F': ' '/oaitun_ue/ {print $2}' | sort -u); do
    iface=$(echo "$iface" | awk '{print $1}')
    TUNNELS+=("$iface")
done

echo "[start-ue] Found ${#TUNNELS[@]} tunnel(s): ${TUNNELS[*]}"

# Allow IPs to settle
sleep 2

# Assign each tunnel its own routing table. Table number derived from index.
TABLE_BASE=9999
echo "[start-ue] Configuring policy routing..."
idx=0
for iface in "${TUNNELS[@]}"; do
    table=$((TABLE_BASE - idx))
    IP=$(ip -4 addr show "$iface" 2>/dev/null | grep -oP 'inet \K[\d.]+')
    if [ -z "$IP" ]; then
        echo "[start-ue] WARNING: $iface has no IPv4 address"
        idx=$((idx + 1))
        continue
    fi
    echo "[start-ue] Slice $((idx + 1)): $IP -> table $table -> $iface"
    ip rule del from "$IP" 2>/dev/null || true
    ip rule del to "$IP" 2>/dev/null || true
    ip route flush table "$table" 2>/dev/null || true
    ip route add default dev "$iface" table "$table"
    ip rule add from "$IP" lookup "$table"
    ip rule add to "$IP" lookup "$table"
    idx=$((idx + 1))
done

ip rule show
echo "[start-ue] Multi-slice UE ready! (${#TUNNELS[@]} tunnel(s) active)"

wait $UE_PID
