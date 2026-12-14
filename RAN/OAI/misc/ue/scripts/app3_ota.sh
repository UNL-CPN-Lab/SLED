#!/bin/bash
# 3-app scenario over the OTA link: telemetry(SD8) + YOLO/GPU(SD1) + iperf(SD3), concurrent.
DUR=${1:-100}
docker exec ue python3 /telemetry_sender.py --host 10.56.0.1 --port 9000 --bind-dev oaitun_ue1p2 --duration $DUR --interval-ms 20 --tag telem >/tmp/a3_t.out 2>&1 &
docker exec ue sh -c "timeout $DUR sh -c 'while :; do python3 /udp_yolo_sender.py /yimg --host 10.56.0.1 --port 9100 --bind-dev oaitun_ue1 --limit 42 --resp-timeout 25 --pace-every 16 --pace-us 200 --tag yolo; done'" >/tmp/a3_y.out 2>&1 &
sleep 2
docker exec ue iperf3 -c 10.56.0.1 -p 5203 -B 10.56.0.4 -t $DUR -u -b 3M -i 20 >/tmp/a3_i.out 2>&1 &
wait
echo "=== 3-APP OTA (${DUR}s) ==="
echo "TELEM (SD8,30%): $(grep -oE '\"recv\": [0-9]+|\"loss_pct\": [0-9.]+|\"mean\": [0-9.]+' /tmp/a3_t.out | tr '\n' ' ')"
echo "YOLO  (SD1,60%): loops=$(grep -c 'done: 42 images' /tmp/a3_y.out) x42, $(grep -oE 'up=[0-9.]+Mbps' /tmp/a3_y.out | tail -1), inf_p50=$(grep -oE '\"inf_ms\": \{\"p50\": [0-9.]+' /tmp/a3_y.out | tail -1 | grep -oE '[0-9.]+$')ms"
echo "IPERF (SD3,10%): $(grep -oE '[0-9.]+ Mbits/sec.*\([0-9.]+%\)' /tmp/a3_i.out | tail -1)"
echo "link after: $(docker exec ue ping -c3 -W2 10.56.0.1 2>/dev/null | grep -oE '[0-9]+% packet loss' | tail -1)"
