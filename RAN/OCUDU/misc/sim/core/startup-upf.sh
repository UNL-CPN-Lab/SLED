#!/bin/bash
# Launch a single open5gs UPF with its TUN device and MASQUERADE rule.
#
# Args:
#   $1 = config path (e.g. /open5gs/core-config/upf-s1.yaml)
#   $2 = TUN name    (e.g. ogstun1)
#   $3 = TUN CIDR    (e.g. 10.45.0.1/16)

set -e

CONFIG="${1:?config path required}"
TUN="${2:?tun name required}"
CIDR="${3:?tun CIDR required}"

# Extract subnet (e.g. 10.45.0.0/16) from the interface CIDR.
SUBNET=$(python3 -c "
import ipaddress
n = ipaddress.ip_interface('$CIDR').network
print(n)
")

echo "[startup-upf] TUN=$TUN CIDR=$CIDR SUBNET=$SUBNET CONFIG=$CONFIG"

# Enable forwarding
sysctl -w net.ipv4.ip_forward=1 || true

# Create TUN if missing
if ! ip link show "$TUN" >/dev/null 2>&1; then
    ip tuntap add name "$TUN" mode tun
fi
ip addr add "$CIDR" dev "$TUN" 2>/dev/null || true
ip link set "$TUN" up
# TX queue 10000 packets, not the TUN default 500: at 500 the queue toward open5gs-upfd overflowed under greedy TCP DL and the
# drops (ogstun tx_dropped = sender TcpRetransSegs) cut SL1 to ~51 % at N=3 (OCUDU-GPUE-RAN 2026-11-03, runs/lcpdiag-N3, qlen10k-N3)
ip link set "$TUN" txqueuelen "${TUN_QLEN:-10000}"

# NAT this UPF's subnet out via the default route (not back through its own TUN)
iptables -t nat -C POSTROUTING -s "$SUBNET" ! -o "$TUN" -j MASQUERADE 2>/dev/null \
    || iptables -t nat -A POSTROUTING -s "$SUBNET" ! -o "$TUN" -j MASQUERADE

mkdir -p /var/log/open5gs

echo "[startup-upf] launching open5gs-upfd"
exec /open5gs/build/src/upf/open5gs-upfd -c "$CONFIG"
