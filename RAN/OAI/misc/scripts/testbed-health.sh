#!/bin/bash
# testbed-health.sh — 5-minute RFSIM acceptance test. Run after any reboot/reset,
# BEFORE real experiments. Checks: pool staged, clean bring-up, 3-tunnel attach,
# per-slice data plane (cold-path tolerant), RTF, and a 20s iperf smoke both ways.
# Exit 0 = healthy. See PREFLIGHT #22 for the failure catalog this guards against.
set -u
R="$(cd "$(dirname "$0")/.." && pwd)"
H="$R/configs/config2-multi-upf-tdm"
CP=10.55.0.10
COMP="docker compose --env-file $R/.env -f $H/compose.yaml --project-directory $H"
fail(){ echo "UNHEALTHY: $*"; exit 1; }

n=$(ls /tmp/yolo_640/*.jpg 2>/dev/null | wc -l); [ "$n" -ge 2000 ] || echo "WARN: /tmp/yolo_640 has $n imgs (restage for app runs)"
echo "[1/5] clean bring-up..."
docker rm -f gnb nrue upf-s1 upf-s8 upf-s3 open5gs-cp open5gs-5gc yolo-srv tel-srv iperf-srv >/dev/null 2>&1
docker network prune -f >/dev/null 2>&1
$COMP up -d >/dev/null 2>&1
for t in $(seq 1 45); do docker ps --format '{{.Names}} {{.Status}}'|grep -q 'gnb .*healthy' && break; sleep 2; done
docker ps --format '{{.Names}} {{.Status}}'|grep -q 'gnb .*healthy' || fail "gNB never healthy"

echo "[2/5] attach (up to 3 UE recreates)..."
ok=0
for r in 1 2 3; do
  for t in $(seq 1 30); do c=$(docker exec nrue sh -c 'ip -o -4 addr 2>/dev/null|grep -c oaitun'|tr -dc 0-9); [ "${c:-0}" -ge 3 ] && { ok=1; break; }; sleep 3; done
  [ "$ok" = 1 ] && break
  $COMP stop nrue >/dev/null 2>&1; $COMP rm -f nrue >/dev/null 2>&1; $COMP up -d nrue >/dev/null 2>&1
done
[ "$ok" = 1 ] || fail "no 3-tunnel attach in 3 tries"

echo "[3/5] per-slice data plane (cold-path tolerant)..."
alive=0
for d in $(docker exec nrue ip -o -4 addr | grep oaitun | awk '{print $2}'); do
  for i in $(seq 1 15); do docker exec nrue ping -c1 -W2 -I "$d" $CP >/dev/null 2>&1 && { alive=$((alive+1)); break; }; done
done
[ "$alive" -ge 3 ] || fail "data plane $alive/3 slices alive"

echo "[4/5] RTF..."
sleep 12
docker logs -t gnb 2>&1 | grep -E 'Frame\.Slot' | tail -8 | python3 -c "
import sys, datetime, re
ts=[]
for line in sys.stdin:
    t=re.sub(r'(\.\d{6})\d*Z$', r'\1+00:00', line.split()[0])
    try: ts.append(datetime.datetime.fromisoformat(t))
    except Exception: pass
d=[(b-a).total_seconds() for a,b in zip(ts,ts[1:])]
if d:
    med=sorted(d)[len(d)//2]
    print('  RTF = %.2f (median %.3fs per 1.28s-sim marker) — idle sprint >1 is normal; note it'%(1.28/med, med))
else: print('  RTF: no markers (mac_log_level too quiet?)')
"

echo "[5/5] iperf smoke 20s each way..."
docker rm -f iperf-srv >/dev/null 2>&1
NRUE_IMG=$(docker inspect nrue --format '{{.Config.Image}}')
docker run -d --name iperf-srv --network container:open5gs-cp --entrypoint sh "$NRUE_IMG" -c 'iperf3 -s -p 5201 -D; sleep infinity' >/dev/null; sleep 2
B8=$(docker exec nrue sh -c "ip -o -4 addr|grep -oE '10\.46\.[0-9]+\.[0-9]+'|head -1")
timeout 8 docker exec nrue iperf3 -c $CP -p 5201 -B "$B8" -R -t 3 >/dev/null 2>&1 || true
docker rm -f iperf-srv >/dev/null 2>&1
docker run -d --name iperf-srv --network container:open5gs-cp --entrypoint sh "$NRUE_IMG" -c 'iperf3 -s -p 5201 -D; sleep infinity' >/dev/null; sleep 2
UL=$(timeout 40 docker exec nrue iperf3 -c $CP -p 5201 -B "$B8" -t 20 -J 2>/dev/null | python3 -c "import json,sys;print('%.0f'%(json.load(sys.stdin)['end']['sum_received']['bits_per_second']/1e6))" 2>/dev/null)
docker rm -f iperf-srv >/dev/null 2>&1
docker run -d --name iperf-srv --network container:open5gs-cp --entrypoint sh "$NRUE_IMG" -c 'iperf3 -s -p 5201 -D; sleep infinity' >/dev/null; sleep 2
timeout 8 docker exec nrue iperf3 -c $CP -p 5201 -B "$B8" -R -t 2 >/dev/null 2>&1 || true
DL=$(timeout 40 docker exec nrue iperf3 -c $CP -p 5201 -B "$B8" -R -t 20 -J 2>/dev/null | python3 -c "import json,sys;print('%.0f'%(json.load(sys.stdin)['end']['sum_received']['bits_per_second']/1e6))" 2>/dev/null)
echo "  iperf UL=${UL:-FAIL} Mb/s  DL=${DL:-FAIL} Mb/s (expect UL>60, DL>150 on sliced 60% SD8... policy-dependent)"
[ -n "${UL:-}" ] && [ -n "${DL:-}" ] && [ "${UL:-0}" -gt 10 ] && [ "${DL:-0}" -gt 10 ] || fail "iperf smoke failed (UL=${UL:-x} DL=${DL:-x})"
echo "HEALTHY ✓ — testbed ready (stack left UP for immediate use)"
