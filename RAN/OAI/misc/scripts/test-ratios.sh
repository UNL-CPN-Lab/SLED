#!/bin/bash
# End-to-end slice-ratio validation.
#   1. Bring the compose stack up (uses .env → ACTIVE_CONFIG).
#   2. Wait for 3 UE tunnels (retries UE if the 3rd session flakes).
#   3. Run parallel iperf3 across all tunnels for DURATION seconds.
#   4. Compare observed shares to the active config's slice_policy.json.
#
# Usage: ./scripts/test-ratios.sh [duration_seconds]

set -euo pipefail

DURATION="${1:-15}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UE="nrue"

# Load ACTIVE_CONFIG (and image tags) from .env
if [ -f "$ROOT/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$ROOT/.env"
    set +a
fi
: "${ACTIVE_CONFIG:?ACTIVE_CONFIG not set — copy .env.example to .env}"

CONFIG_DIR="$ROOT/configs/$ACTIVE_CONFIG"
POLICY="$CONFIG_DIR/slice_policy.json"

if [ ! -f "$POLICY" ]; then
    echo "[test-ratios] policy not found: $POLICY" >&2
    exit 1
fi

echo "[test-ratios] ACTIVE_CONFIG=$ACTIVE_CONFIG"
echo "[test-ratios] bringing stack up"
docker compose -f "$ROOT/docker-compose.yaml" up -d

echo "[test-ratios] waiting for 3 tunnels..."
"$ROOT/scripts/wait-tunnels.sh" 3 "$ROOT/docker-compose.yaml" "$UE"

# Discover tunnel iface -> IP
mapfile -t TUNNELS < <(
    docker exec "$UE" ip -o -4 addr show 2>/dev/null \
        | awk '/oaitun_ue/ {
                iface = $2;
                sub(/\/.*/, "", $4);
                print iface "\t" $4;
              }' \
        | sort
)

if [ "${#TUNNELS[@]}" -lt 3 ]; then
    echo "[test-ratios] fewer than 3 tunnels, cannot run 3-slice test" >&2
    exit 1
fi

# Convention: PDU-session-order → SD, per the UE multi-slice config.
declare -A IFACE_SD=(
    ["oaitun_ue1"]=1
    ["oaitun_ue1p2"]=8
    ["oaitun_ue1p3"]=3
)

# Read policy: SD -> max_ratio
declare -A SD_RATIO
while IFS=$'\t' read -r sd ratio; do
    [ -z "$sd" ] && continue
    SD_RATIO[$sd]=$ratio
done < <(jq -r '.rrmPolicyRatio[] | select(.sd != null) | "\(.sd)\t\(.max_ratio)"' "$POLICY")

# Parallel iperf3 flows
TMPDIR=$(mktemp -d)
trap 'rm -rf "$TMPDIR"' EXIT
PIDS=()
port=5200
for entry in "${TUNNELS[@]}"; do
    iface=$(echo "$entry" | awk '{print $1}')
    ip=$(echo   "$entry" | awk '{print $2}')
    out="$TMPDIR/$iface.log"
    (docker exec "$UE" iperf3 -c 10.55.0.10 -p "$port" -B "$ip" -R -t "$DURATION" -J >"$out" 2>&1) &
    PIDS+=($!)
    port=$((port + 1))
done
for pid in "${PIDS[@]}"; do wait "$pid" || true; done

printf "\n%-18s %-4s %-10s %-10s %-10s %-10s\n" \
    "Iface" "SD" "Policy%" "Obs Mbps" "Obs%" "Delta pp"
printf "%s\n" "---------------------------------------------------------------"

TOTAL=0
declare -A OBS_MBPS
for entry in "${TUNNELS[@]}"; do
    iface=$(echo "$entry" | awk '{print $1}')
    out="$TMPDIR/$iface.log"
    mbps=$(jq -r '.end.sum_received.bits_per_second // 0' "$out" 2>/dev/null \
             | awk '{printf "%.1f", $1/1e6}')
    OBS_MBPS[$iface]=$mbps
    TOTAL=$(awk -v t="$TOTAL" -v m="$mbps" 'BEGIN{printf "%.1f", t + m}')
done

for entry in "${TUNNELS[@]}"; do
    iface=$(echo "$entry" | awk '{print $1}')
    sd=${IFACE_SD[$iface]:-?}
    policy_pct=${SD_RATIO[$sd]:-?}
    obs_mbps=${OBS_MBPS[$iface]}
    obs_pct=$(awk -v m="$obs_mbps" -v t="$TOTAL" 'BEGIN{if (t>0) printf "%.1f", m*100/t; else print "-"}')
    delta=$(awk -v o="$obs_pct" -v p="$policy_pct" 'BEGIN{if (p=="?" || o=="-") print "-"; else printf "%+.1f", o - p}')
    printf "%-18s %-4s %-10s %-10s %-10s %-10s\n" \
        "$iface" "$sd" "$policy_pct" "$obs_mbps" "$obs_pct" "$delta"
done

echo
printf "Aggregate: %s Mbps\n" "$TOTAL"
