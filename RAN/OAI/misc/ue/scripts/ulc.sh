#!/bin/bash
# Contended UL across all 3 slices, auto-detected IPs. Detached.
rm -f /tmp/ulc_done /tmp/ulc.txt
SD1=$(docker exec ue ip -o -4 addr 2>/dev/null | grep -E 'oaitun_ue1 ' | grep -oE 'inet [0-9.]+' | awk '{print $2}')
SD8=$(docker exec ue ip -o -4 addr 2>/dev/null | grep 'oaitun_ue1p2' | grep -oE 'inet [0-9.]+' | awk '{print $2}')
SD3=$(docker exec ue ip -o -4 addr 2>/dev/null | grep 'oaitun_ue1p3' | grep -oE 'inet [0-9.]+' | awk '{print $2}')
echo "SD1=$SD1 SD8=$SD8 SD3=$SD3" > /tmp/ulc.txt
echo "-- contended UL (SD1/SD8/SD3, TCP, 12s) --" >> /tmp/ulc.txt
timeout 20 docker exec ue iperf3 -c 10.55.0.10 -p 5201 -B "$SD1" -t 12 -O 2 2>/dev/null | grep receiver | sed 's/^/SD1(60%): /' >> /tmp/ulc.txt &
timeout 20 docker exec ue iperf3 -c 10.55.0.10 -p 5202 -B "$SD8" -t 12 -O 2 2>/dev/null | grep receiver | sed 's/^/SD8(30%): /' >> /tmp/ulc.txt &
timeout 20 docker exec ue iperf3 -c 10.55.0.10 -p 5203 -B "$SD3" -t 12 -O 2 2>/dev/null | grep receiver | sed 's/^/SD3(10%): /' >> /tmp/ulc.txt &
wait
echo "-- ue up? $(docker ps --format '{{.Names}}' | grep -c '^ue$') --" >> /tmp/ulc.txt
touch /tmp/ulc_done
