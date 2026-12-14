#!/bin/bash
# ============================================================================
# launch-bs.sh — EASY LAUNCHER for the OTA n78 TDM BASE STATION (core + gNB).
# Runs on a BS host (the GPC today, avhi@cse tomorrow) from the oai-slicing
# repo root, or by absolute path. Drives the USRP X300 at 3.6 GHz (band n78).
#
#   Usage:   ./configs/config3-ota-x300-tdm/launch-bs.sh
#   Env:     X300_NIC=enp1s0     # 10GbE iface wired to the X300 (GPC=enp1s0,
#                                 #   a T14 with a TB adapter is usually enp34s0)
#            SKIP_SAFETY=0        # never set to 1 for a real antenna run
#
# ⚠ REAL RF: the gNB TRANSMITS on n78 @ 3.6 GHz the instant it starts. This
#   script HARD-STOPS for an RF-safety confirmation before keying the radio.
# ============================================================================
set -euo pipefail

CFG=config3-ota-x300-tdm
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
NIC="${X300_NIC:-enp1s0}"
X300_IP="192.168.40.2"
cd "$ROOT"
echo "[bs] repo=$ROOT  nic=$NIC  config=$CFG"

# 1) Host prep (idempotent): X300 data net + socket buffers.
echo "[bs] host prep on $NIC ..."
sudo ip addr replace 192.168.40.1/24 dev "$NIC"
sudo ip link set "$NIC" mtu 9000 up
sudo sysctl -w net.core.rmem_max=24912805 net.core.wmem_max=24912805 >/dev/null

# 2) Confirm the X300 is physically present (ping over Ethernet — NOT a transmit).
if ! ping -c1 -W2 "$X300_IP" >/dev/null 2>&1; then
  echo "[bs] ERROR: X300 not reachable at $X300_IP on $NIC (check cabling/power/NIC name)." >&2
  exit 1
fi
echo "[bs] X300 present at $X300_IP."

# 3) RF-SAFETY GATE — hard stop before transmit.
if [ "${SKIP_SAFETY:-0}" != "1" ]; then
  cat <<'EOF'

  ############### RF-SAFETY CONFIRMATION (n78 @ 3.6 GHz) ###############
   The gNB will TRANSMIT as soon as it starts. Confirm ALL are TRUE:
     1) Antenna OR cabled attenuator/load connected to the X300 TX/RX port
     2) Band n78 @ 3.6 GHz authorized for OTA at THIS location (CBRS 3550-3700)
     3) Antennas are 3.6 GHz parts — NOT the 5.5 GHz n46 set
     4) Personnel clear of the antenna
  #####################################################################
EOF
  read -r -p "  Type YES to key the radio: " ans
  [ "$ans" = "YES" ] || { echo "[bs] aborted — radio NOT keyed."; exit 1; }
fi

# 4) Bring up core + gNB. Free subnet 10.55.0.0/16 from any prior stack first.
export ACTIVE_CONFIG="$CFG"
ACTIVE_CONFIG=config1-tdm docker compose down --remove-orphans 2>/dev/null || true
docker compose down --remove-orphans 2>/dev/null || true
docker compose up -d
echo "[bs] core + gNB up. Watch the radio:  docker logs -f gnb"
echo "[bs] expect: 'Cell is configured' then RA/Msg2 when the UE syncs."
