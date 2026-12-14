#!/bin/bash
# Wait until N tunnels are up on the UE container AND their data planes
# actually forward packets. Restarts the UE up to MAX_RETRIES times to work
# around two intermittent OAI UE attach issues:
#   - the 3rd PDU session sometimes not establishing
#   - an occasional "crossed" attach where a session's traffic exits on the
#     wrong bearer (harmless with a single UPF, a hard drop with per-slice
#     UPFs) — detected here by pinging through every tunnel
#
# Usage: ./scripts/wait-tunnels.sh <expected_count> [compose-file] [ue-container]

set -euo pipefail

EXPECTED="${1:-3}"
COMPOSE="${2:-$(cd "$(dirname "$0")/.." && pwd)/docker-compose.yaml}"
UE="${3:-nrue}"
PING_TARGET="${PING_TARGET:-10.55.0.10}"

MAX_RETRIES=10
WAIT_PER_ATTEMPT=90

count_tunnels() {
    docker exec "$UE" ip -o addr show 2>/dev/null \
        | grep -c 'oaitun_ue[a-z0-9]* .*inet '
    return 0
}

tunnel_ips() {
    docker exec "$UE" ip -o -4 addr show 2>/dev/null \
        | awk '/oaitun_ue/ { sub(/\/.*/, "", $4); print $4 }'
    return 0
}

data_plane_ok() {
    # Every tunnel must prove it can reach the core. A genuinely crossed
    # attach gives 100% loss FOREVER, while a healthy-but-cold path just
    # answers slowly (first pings can take >500ms and drop). So the pass
    # criterion is "at least one ICMP reply within the window", probed one
    # ping at a time for up to ~40s per tunnel.
    local ip ok=0 total=0 i
    for ip in $(tunnel_ips); do
        total=$((total + 1))
        local got=0
        for i in $(seq 1 20); do
            if docker exec "$UE" ping -c 1 -W 2 -I "$ip" "$PING_TARGET" >/dev/null 2>&1; then
                got=1
                break
            fi
        done
        if [ "$got" -eq 1 ]; then
            ok=$((ok + 1))
        else
            echo "[wait-tunnels] data plane check FAILED for $ip (no reply in ~40s — crossed attach)"
        fi
    done
    [ "$ok" -eq "$total" ] && [ "$total" -ge "$EXPECTED" ]
}

for attempt in $(seq 1 "$MAX_RETRIES"); do
    echo "[wait-tunnels] attempt $attempt/$MAX_RETRIES (need $EXPECTED, waiting up to ${WAIT_PER_ATTEMPT}s)"
    end=$((SECONDS + WAIT_PER_ATTEMPT))
    while [ "$SECONDS" -lt "$end" ]; do
        n=$(count_tunnels)
        if [ "$n" -ge "$EXPECTED" ]; then
            # tunnels exist; give the last PDU session a moment, then verify
            sleep 3
            if data_plane_ok; then
                echo "[wait-tunnels] $n tunnels up, data plane verified:"
                docker exec "$UE" ip -o addr show | grep oaitun | grep -v inet6
                exit 0
            fi
            echo "[wait-tunnels] tunnels up but data plane broken (crossed attach?) — re-attaching"
            break
        fi
        sleep 3
    done
    if [ $((attempt % 3)) -eq 0 ]; then
        # every 3rd failure also clear the gNB's UE context — biases the
        # PDU-session establishment race toward a clean in-order attach
        echo "[wait-tunnels] restarting gNB + UE..."
        docker compose -f "$COMPOSE" restart gnb >/dev/null 2>&1 || true
        sleep 5
    else
        echo "[wait-tunnels] restarting UE..."
    fi
    docker compose -f "$COMPOSE" restart nrue >/dev/null 2>&1 || true
done

echo "[wait-tunnels] gave up after $MAX_RETRIES attempts" >&2
docker exec "$UE" ip -o addr show 2>/dev/null | grep oaitun | grep -v inet6 >&2 || true
exit 1
