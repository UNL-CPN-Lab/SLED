#!/bin/bash
# Recreate the UE (it crashed under UL load), re-attach, then measure a single
# gentle SD8 uplink flow. Detached so nothing stalls the caller.
cd ~/oai-slicing/configs/config4-ota-multi-upf-tdm
rm -f /tmp/ulm_done /tmp/ulm.txt
NIC=$(for d in /sys/class/net/en*; do [ "$(cat "$d/speed" 2>/dev/null)" = 10000 ] && { basename "$d"; break; }; done)
sudo nmcli device set "$NIC" managed no 2>/dev/null
sudo ip addr replace 192.168.40.1/24 dev "$NIC" 2>/dev/null
sudo ip link set "$NIC" mtu 9000 up 2>/dev/null
docker compose --env-file ~/oai-slicing/.env -f compose-ue.yaml up -d --force-recreate ue >/dev/null 2>&1
for i in $(seq 1 30); do
  n=$(docker exec ue ip -o -4 addr 2>/dev/null | grep -c oaitun_ue1)
  [ "$n" -ge 3 ] && break
  sleep 2
done
echo "tunnels=$(docker exec ue ip -o -4 addr 2>/dev/null | grep -c oaitun_ue1)" >> /tmp/ulm.txt
echo "-- SD8 UL (single, TCP, 8s) --" >> /tmp/ulm.txt
timeout 16 docker exec ue iperf3 -c 10.55.0.10 -p 5202 -B 10.46.0.2 -t 8 -O 1 2>&1 | grep -E "sender|receiver|refused|error|not running" >> /tmp/ulm.txt
echo "-- ue still up? $(docker ps --format '{{.Names}}' | grep -c '^ue$') --" >> /tmp/ulm.txt
touch /tmp/ulm_done
