#!/bin/bash
# Detached UL throughput test: SD8 alone (ceiling) + contended 3-slice UL split.
rm -f /tmp/ul_done /tmp/ul_result.txt
{
  echo "== SD8 UL alone (ceiling) =="
  timeout 14 docker exec ue iperf3 -c 10.55.0.10 -p 5202 -B 10.46.0.2 -t 8 -O 1 2>/dev/null | grep -E "sender|receiver"
  echo "== contended UL (SD1/SD8/SD3 simultaneously) =="
  timeout 20 docker exec ue iperf3 -c 10.55.0.10 -p 5201 -B 10.45.0.2 -t 12 -O 2 2>/dev/null | grep receiver | sed 's/^/SD1: /' &
  timeout 20 docker exec ue iperf3 -c 10.55.0.10 -p 5202 -B 10.46.0.2 -t 12 -O 2 2>/dev/null | grep receiver | sed 's/^/SD8: /' &
  timeout 20 docker exec ue iperf3 -c 10.55.0.10 -p 5203 -B 10.47.0.2 -t 12 -O 2 2>/dev/null | grep receiver | sed 's/^/SD3: /' &
  wait
} > /tmp/ul_result.txt 2>&1
touch /tmp/ul_done
