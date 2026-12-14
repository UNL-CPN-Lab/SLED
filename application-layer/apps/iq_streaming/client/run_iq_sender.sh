#!/usr/bin/env bash
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
# run_iq_sender.sh — run the IQ slice sender on the UE host for DURATION seconds.
#
#   ./run_iq_sender.sh 120                       the standard run (CLAUDE.md rule 1); adds config_iq.SENDER_ARGS
#   ./run_iq_sender.sh 120 --from-oldest         also send what is already in the ring (up to 8 snapshots)
#   ./run_iq_sender.sh 5 --status                (any duration) print the ring/UE state once and exit
#   sudo ./run_iq_sender.sh 120 --request-every 10   on-request captures need write access to the ring
#
# Pins the sender to the free E-cores 14-19 (GATE0_UE_HOST.md) with taskset, and refuses to run on
# cores 0-13: 0-7 are the softmodem's, 8-13 the load generators' (CLAUDE.md rule 5). iq_sender.py checks
# its affinity again, and against the ue container's cpuset (docker inspect, metadata only).
# IQ_SENDER_CORES=16-19 ./run_iq_sender.sh 120   overrides the core list (still refused if it touches 0-13).
#
# Everything printed is also kept in results/iq_sender_<date>.txt next to this script.
set -u
cd "$(dirname "$0")"

DUR=${1:-}
case "$DUR" in
  ''|*[!0-9.]*) echo "usage: $0 DURATION_S [iq_sender.py options]   (120 is the standard)"; exit 2 ;;
esac
shift

if [ ! -f ../iqsnap_layout.py ] || [ ! -f ../config_iq.py ] || [ ! -f ../sigmf_meta.py ]; then
  if [ ! -f iqsnap_layout.py ] || [ ! -f config_iq.py ] || [ ! -f sigmf_meta.py ]; then
    echo "iqsnap_layout.py, config_iq.py or sigmf_meta.py is missing: copy the whole iq_slice/ folder, not client/ alone"
    exit 2
  fi
fi
if ! command -v taskset >/dev/null 2>&1; then
  echo "taskset not found (package util-linux)"; exit 2
fi

CORES=${IQ_SENDER_CORES:-14-19}
NCPU=$(nproc --all)
LIST=""
IFS=, read -ra PARTS <<< "$CORES"
for p in "${PARTS[@]}"; do
  if [[ $p =~ ^([0-9]+)-([0-9]+)$ ]]; then
    for ((c = BASH_REMATCH[1]; c <= BASH_REMATCH[2]; c++)); do LIST="$LIST $c"; done
  elif [[ $p =~ ^[0-9]+$ ]]; then
    LIST="$LIST $p"
  else
    echo "bad core list '$CORES'"; exit 2
  fi
done
if [ -z "$LIST" ]; then echo "empty core list"; exit 2; fi
for c in $LIST; do
  if [ "$c" -le 13 ]; then
    echo "refusing: core $c is a softmodem (0-7) or load-generator (8-13) core; the sender runs on 14-19"; exit 2
  fi
  if [ "$c" -ge "$NCPU" ]; then
    echo "refusing: core $c does not exist on this host ($NCPU CPUs)"; exit 2
  fi
done

# the send mode comes from config_iq.py (SENDER_ARGS, e.g. "--latest --inflight 2"); options given here follow it
SENDER_ARGS=$(python3 -B -c "import sys; sys.path[:0] = ['..', '.']; import config_iq as c; print(getattr(c, 'SENDER_ARGS', ''))") || exit 2
read -ra SARGS <<< "$SENDER_ARGS"

mkdir -p results
OUT="results/iq_sender_$(date +%Y%m%d-%H%M%S).txt"
# tee -i: Ctrl-C reaches the sender (which then prints its SUMMARY) but does not kill tee before it is saved
taskset -c "$CORES" python3 -u -B iq_sender.py --duration "$DUR" "${SARGS[@]}" "$@" 2>&1 | tee -i "$OUT"
RC=${PIPESTATUS[0]}
echo "output saved to $PWD/$OUT"
exit "$RC"
