#!/bin/bash
# Launch a single open5gs UPF with its TUN device and MASQUERADE rule.
#
# Args:
#   $1 = config path (e.g. /open5gs/core-config/upf-s1.yaml)
#   $2 = TUN name    (e.g. ogstun1)
#   $3 = TUN CIDR    (e.g. 10.45.0.1/16)
#   $4 = EXTRA CIDR  (optional) — a second subnet on the SAME TUN, so one UPF can
#        serve two DNNs. Needed because the Pixel's APN is literally "srsapn"
#        while the USRP UE uses "srsapn1"; each DNN needs its own address pool.

set -e

CONFIG="${1:?config path required}"
TUN="${2:?tun name required}"
CIDR="${3:?tun CIDR required}"
EXTRA_CIDR="${4:-}"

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

# NAT this UPF's subnet out via the default route (not back through its own TUN)
iptables -t nat -C POSTROUTING -s "$SUBNET" ! -o "$TUN" -j MASQUERADE 2>/dev/null \
    || iptables -t nat -A POSTROUTING -s "$SUBNET" ! -o "$TUN" -j MASQUERADE

# Optional second subnet on the same TUN (second DNN served by this UPF).
if [ -n "$EXTRA_CIDR" ]; then
    EXTRA_SUBNET=$(python3 -c "
import ipaddress
print(ipaddress.ip_interface('$EXTRA_CIDR').network)
")
    echo "[startup-upf] EXTRA_CIDR=$EXTRA_CIDR SUBNET=$EXTRA_SUBNET"
    ip addr add "$EXTRA_CIDR" dev "$TUN" 2>/dev/null || true
    iptables -t nat -C POSTROUTING -s "$EXTRA_SUBNET" ! -o "$TUN" -j MASQUERADE 2>/dev/null \
        || iptables -t nat -A POSTROUTING -s "$EXTRA_SUBNET" ! -o "$TUN" -j MASQUERADE
fi

mkdir -p /var/log/open5gs

echo "[startup-upf] launching open5gs-upfd"
exec /open5gs/build/src/upf/open5gs-upfd -c "$CONFIG"
