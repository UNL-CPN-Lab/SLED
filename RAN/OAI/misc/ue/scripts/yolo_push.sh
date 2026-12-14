#!/bin/bash
# Push YOLO throughput over the OTA link: sweep pacing + concurrency, watch the link.
DUR=${1:-25}
yrun(){ N=$1; PE=$2; PU=$3
  for j in $(seq 1 $N); do
    docker exec ue sh -c "timeout $DUR sh -c 'while :; do python3 /udp_yolo_sender.py /yimg --host 10.56.0.1 --port 9100 --bind-dev oaitun_ue1 --limit 42 --resp-timeout 25 --pace-every $PE --pace-us $PU --tag y$j; done'" >/tmp/yp_$j.out 2>&1 &
  done
  wait
  tot=0; img=0
  for j in $(seq 1 $N); do
    u=$(grep -oE 'up=[0-9.]+Mbps' /tmp/yp_$j.out | tail -1 | grep -oE '[0-9.]+')
    l=$(grep -c 'done: 42 images' /tmp/yp_$j.out)
    tot=$(echo "$tot ${u:-0}" | awk '{print $1+$2}'); img=$((img + l*42))
  done
  inf=$(grep -oE '"inf_ms": \{"p50": [0-9.]+' /tmp/yp_1.out | tail -1 | grep -oE '[0-9.]+$')
  echo "N=$N pace=$PE/$PU -> aggregate up=$(printf '%.1f' $tot) Mbps, $img imgs, inf_p50=${inf:-?}ms"
}
echo "baseline (default pacing)"; yrun 1 3 5000
echo "1 stream, light pacing";    yrun 1 16 200
echo "3 streams, light pacing";   yrun 3 16 200
echo "link after: $(docker exec ue ping -c3 -W2 10.56.0.1 2>/dev/null | grep -oE '[0-9]+% packet loss' | tail -1)"
