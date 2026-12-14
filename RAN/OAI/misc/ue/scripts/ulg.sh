#!/bin/bash
# UL measurement with the CORRECT current IPs (auto-detected), single flows so the
# softmodem TX doesn't get overrun. Detached.
rm -f /tmp/ulg_done /tmp/ulg.txt
SD8=$(docker exec ue ip -o -4 addr 2>/dev/null | grep 'oaitun_ue1p2' | grep -oE 'inet [0-9.]+' | awk '{print $2}')
SD1=$(docker exec ue ip -o -4 addr 2>/dev/null | grep -E 'oaitun_ue1 ' | grep -oE 'inet [0-9.]+' | awk '{print $2}')
echo "SD1=$SD1  SD8=$SD8" > /tmp/ulg.txt
echo "-- SD8 UL alone (TCP, 8s) --" >> /tmp/ulg.txt
timeout 16 docker exec ue iperf3 -c 10.55.0.10 -p 5202 -B "$SD8" -t 8 -O 1 2>&1 | grep -E "sender|receiver|error" >> /tmp/ulg.txt
echo "-- ue up? $(docker ps --format '{{.Names}}' | grep -c '^ue$') --" >> /tmp/ulg.txt
touch /tmp/ulg_done
