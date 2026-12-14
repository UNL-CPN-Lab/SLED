#!/bin/bash
# Final UL probe: rate-capped UDP uplink, no slice-bind (avoids the -B address
# error), gentle on the softmodem. Detached.
rm -f /tmp/ulf_done /tmp/ulf.txt
echo "tunnels: $(docker exec ue ip -o -4 addr 2>/dev/null | grep -oE 'oaitun_ue1[p0-9]* +inet +[0-9.]+' | tr '\n' ' ')" > /tmp/ulf.txt
echo "-- UL UDP (no bind, -b 25M, 8s) --" >> /tmp/ulf.txt
timeout 16 docker exec ue iperf3 -c 10.55.0.10 -p 5202 -u -b 25M -t 8 -O 1 2>&1 | grep -iE "receiver|error|refused|bitrate" >> /tmp/ulf.txt
echo "-- ue up after? $(docker ps --format '{{.Names}}' | grep -c '^ue$') --" >> /tmp/ulf.txt
touch /tmp/ulf_done
