#!/bin/bash
# ============================================================================
# launch-ue.sh — EASY LAUNCHER for the OTA n78 UE (nr-UE on the laptop's X300).
# Runs on UE1 from the oai-slicing repo root. Brings up the UE, waits for the
# 3 PDU-session tunnels, then prints them.
#
#   Usage:   ./configs/config3-ota-x300-tdm/launch-ue.sh
#   Env:     X300_NIC=enp34s0    # 10GbE iface wired to the UE's X300
#
# ⚠ REAL RF: the UE transmits PRACH/PUSCH once it syncs. Only run this AFTER the
#   gNB (launch-bs.sh) is up on the BS host and RF-safety is confirmed.
# ============================================================================
set -euo pipefail

CFG=config3-ota-x300-tdm
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
NIC="${X300_NIC:-enp34s0}"
X300_IP="192.168.40.2"
cd "$ROOT"
echo "[ue] repo=$ROOT  nic=$NIC  config=$CFG"

# 1) Host prep (idempotent). UE is timing-sensitive → performance governor.
echo "[ue] host prep on $NIC ..."
sudo ip addr replace 192.168.40.1/24 dev "$NIC"
sudo ip link set "$NIC" mtu 9000 up
sudo sysctl -w net.core.rmem_max=24912805 net.core.wmem_max=24912805 >/dev/null
sudo cpupower frequency-set -g performance >/dev/null 2>&1 || echo "[ue] (cpupower not available — skipping governor)"

# 2) Confirm the UE's X300 is present.
if ! ping -c1 -W2 "$X300_IP" >/dev/null 2>&1; then
  echo "[ue] ERROR: X300 not reachable at $X300_IP on $NIC." >&2
  exit 1
fi
echo "[ue] X300 present at $X300_IP."

# 3) RF-safety reminder (the UE also transmits).
read -r -p "  Is the gNB up and RF-safety confirmed? Type YES to start the UE radio: " ans
[ "$ans" = "YES" ] || { echo "[ue] aborted."; exit 1; }

# 4) Bring up the UE.
docker compose -f "configs/$CFG/compose-ue.yaml" up -d
echo "[ue] UE starting. Log:  docker logs -f ue   (expect 'UE synchronized' + 3x 'PDU Session ... Accept')"

# 5) Wait for the 3 tunnels.
echo "[ue] waiting for 3 tunnels (up to 120s)..."
for i in $(seq 1 60); do
  n=$(docker exec ue ip -o -4 addr show 2>/dev/null | grep -c 'oaitun_ue' || true)
  if [ "${n:-0}" -ge 3 ]; then
    echo "[ue] $n tunnels up:"
    docker exec ue ip -o -4 addr show | grep oaitun_ue
    echo "[ue] ready. Run the 3-slice iperf test from the repo root:  ./scripts/test-ratios.sh"
    exit 0
  fi
  sleep 2
done
echo "[ue] WARNING: fewer than 3 tunnels after 120s — check 'docker logs ue' (attach/PDU flake)."
