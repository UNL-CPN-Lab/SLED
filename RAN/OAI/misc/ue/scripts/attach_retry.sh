#!/bin/bash
# Detached persistent attach loop — 5 fresh UE recreates, stops on first success.
cd ~/oai-slicing/configs/config4-ota-multi-upf-tdm
rm -f /tmp/attach_done /tmp/attach_result.txt
NIC=$(for d in /sys/class/net/en*; do [ "$(cat "$d/speed" 2>/dev/null)" = 10000 ] && { basename "$d"; break; }; done)
sudo nmcli device set "$NIC" managed no 2>/dev/null
sudo ip addr replace 192.168.40.1/24 dev "$NIC" 2>/dev/null
sudo ip link set "$NIC" mtu 9000 up 2>/dev/null
res="NO ATTACH after 5 attempts (RA keeps failing)"
for attempt in 1 2 3 4 5; do
  docker rm -f ue >/dev/null 2>&1
  docker compose --env-file ~/oai-slicing/.env -f compose-ue.yaml up -d ue >/dev/null 2>&1
  for i in $(seq 1 20); do
    n=$(docker exec ue ip -o -4 addr 2>/dev/null | grep -c oaitun_ue1)
    if [ "$n" -ge 3 ]; then
      res="ATTACHED on attempt $attempt: $(docker exec ue ip -o -4 addr 2>/dev/null | grep -oE 'oaitun_ue1[p0-9]* +inet +[0-9.]+' | tr '\n' ' ')"
      break 2
    fi
    sleep 2
  done
  echo "attempt $attempt failed" >> /tmp/attach_result.txt
done
echo "$res" >> /tmp/attach_result.txt
touch /tmp/attach_done
