#!/usr/bin/env bash
# Open5GS core for the OCUDU V-C2 simulation on the workstation (x86): control plane + seven UPFs, one per slice, on the docker
# network vc2-net (10.79.0.0/16; 10.78 is held by sensorslicer's rfsim network). Same Open5GS image as the over-the-air rig.
# The core always runs all seven UPFs, whatever N; a run with N slices uses the first N of the paper's order.
#   run_core.sh up | down | logs | status
#   slice  SD  DNN      UPF address   tun      UE subnet
#   telem   3  srsapn3  10.79.0.13    ogstun3  10.47
#   cam1    1  srsapn1  10.79.0.11    ogstun1  10.45
#   iperf1  8  srsapn8  10.79.0.12    ogstun2  10.46
#   lidar1  4  srsapn4  10.79.0.14    ogstun4  10.48
#   gifmap  5  srsapn5  10.79.0.15    ogstun5  10.49
#   msglog  6  srsapn6  10.79.0.16    ogstun6  10.50
#   audio   7  srsapn7  10.79.0.17    ogstun7  10.51
# Adapted 2026-10-29 from OAI-GPUE/archive/slicing-dgx/bridge/run_core.sh (DGX, 3 UPFs) and the 7-UPF core of
# oai-slicing/finalpaper/AIoT/Supplementary_ScalabilityOTA/configs/core (10.55 -> 10.79). CPUSET pins the containers.
set -u
W=$(cd "$(dirname "$0")" && pwd)
C=$W/core; N=$C/net-10.79.0-7slice
IMG=${CORE_IMG:-open5gs-docker:v2.0-tdm}
UPFS="s1:11:ogstun1:10.45 s8:12:ogstun2:10.46 s3:13:ogstun3:10.47 s4:14:ogstun4:10.48 s5:15:ogstun5:10.49 s6:16:ogstun6:10.50 s7:17:ogstun7:10.51"
net() { docker network inspect vc2-net > /dev/null 2>&1 || docker network create --subnet 10.79.0.0/16 --gateway 10.79.0.1 vc2-net > /dev/null; }
case ${1:-} in
  up)
    net
    docker rm -f vc2-core $(for u in $UPFS; do echo vc2-upf-${u%%:*}; done) > /dev/null 2>&1
    docker run -d --name vc2-core --network vc2-net --ip 10.79.0.10 \
      ${CPUSET:+--cpuset-cpus $CPUSET} --cap-add NET_ADMIN --device /dev/net/tun --sysctl net.ipv4.ip_forward=1 \
      -e MONGODB_IP=127.0.0.1 -e OPEN5GS_IP=10.79.0.10 -e UPF_ADVERTISE_IP=10.79.0.10 -e UE_IP_BASE=10.58.0 \
      -e SUBSCRIBER_DB=subscriber_db.csv -e MCC=001 -e MNC=01 \
      -v $C/subscriber_db.csv:/open5gs/subscriber_db.csv:ro \
      -v $N/open5gs-5gc.yml:/open5gs/open5gs-5gc.yml:ro \
      -v $C/startup-core.sh:/open5gs/core-config/startup.sh:ro \
      -v $C/seed-subscribers.py:/open5gs/core-config/seed-subscribers.py:ro \
      -v $C/subscribers-7slice.json:/open5gs/core-config/subscribers.json:ro \
      $IMG /bin/bash /open5gs/core-config/startup.sh /open5gs/open5gs-5gc.yml > /dev/null
    for i in $(seq 1 90); do docker exec vc2-core test -f /tmp/core-ready 2>/dev/null && { echo "core ready after ${i}s"; break; }; sleep 1; done
    for u in $UPFS; do IFS=: read s a t sub <<< "$u"
      docker run -d --name vc2-upf-$s --network vc2-net --ip 10.79.0.$a \
        ${CPUSET:+--cpuset-cpus $CPUSET} --cap-add NET_ADMIN --device /dev/net/tun --sysctl net.ipv4.ip_forward=1 \
        -v $N/upf-$s.yaml:/etc/open5gs/upf.yaml:ro -v $C/startup-upf.sh:/usr/local/bin/startup-upf.sh:ro \
        --entrypoint "" $IMG bash /usr/local/bin/startup-upf.sh /etc/open5gs/upf.yaml $t $sub.0.1/16 > /dev/null
    done
    sleep 3; "$0" status ;;
  status) docker ps --filter name=vc2- --format '{{.Names}} {{.Status}}' | sort ;;
  # docker stop, never compose down / rm of a running core with subscriber state (hard rule 5); "down" stops, "rm" removes stopped ones
  down) docker stop vc2-core $(for u in $UPFS; do echo vc2-upf-${u%%:*}; done) 2>&1 | tr '\n' ' '; echo ;;
  rm)   docker rm vc2-core $(for u in $UPFS; do echo vc2-upf-${u%%:*}; done) 2>&1 | tr '\n' ' '; echo ;;
  logs) docker logs --tail 30 vc2-core 2>&1; for u in $UPFS; do echo "---- ${u%%:*}"; docker logs --tail 4 vc2-upf-${u%%:*} 2>&1; done ;;
  *) sed -n 2,15p "$0"; exit 2 ;;
esac
