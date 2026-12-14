#!/bin/bash
# Retry UE recreate until 3 tunnels, then measure SD8 uplink with rate-capped UDP
# (avoids the flat-out TCP TX that crashed the softmodem). Detached.
cd ~/oai-slicing/configs/config4-ota-multi-upf-tdm
rm -f /tmp/ulm2_done /tmp/ulm2.txt
NIC=$(for d in /sys/class/net/en*; do [ "$(cat "$d/speed" 2>/dev/null)" = 10000 ] && { basename "$d"; break; }; done)
sudo nmcli device set "$NIC" managed no 2>/dev/null
sudo ip addr replace 192.168.40.1/24 dev "$NIC" 2>/dev/null
sudo ip link set "$NIC" mtu 9000 up 2>/dev/null
n=0
for a in 1 2 3; do
  docker rm -f ue >/dev/null 2>&1
  docker compose --env-file ~/oai-slicing/.env -f compose-ue.yaml up -d ue >/dev/null 2>&1
  for i in $(seq 1 25); do
    n=$(docker exec ue ip -o -4 addr 2>/dev/null | grep -c oaitun_ue1)
    [ "$n" -ge 3 ] && break
    sleep 2
  done
  [ "$n" -ge 3 ] && { echo "3 tunnels on attempt $a" >> /tmp/ulm2.txt; break; }
  echo "attempt $a: only $n tunnels, retrying" >> /tmp/ulm2.txt
done
if [ "$n" -ge 3 ]; then
  echo "-- SD8 UL (UDP -b 20M, 8s) --" >> /tmp/ulm2.txt
  timeout 16 docker exec ue iperf3 -c 10.55.0.10 -p 5202 -B 10.46.0.2 -u -b 20M -t 8 -O 1 2>&1 | grep -E "receiver|refused|error" >> /tmp/ulm2.txt
fi
echo "-- ue up? $(docker ps --format '{{.Names}}' | grep -c '^ue$') --" >> /tmp/ulm2.txt
touch /tmp/ulm2_done
