#!/usr/bin/env bash
# OCUDU V-C2 campaign: TRIALS passes per N, N interleaved (trial 1 of every N, then trial 2, ...), 240 s UL + 240 s DL wall each, one attach
#   per trial; a rerun resumes after the counted trials.
# A pass that fails (exit code != 0: no attach, dead slice, gNB not at the AMF) or that vc2_parse.py flags FREEZE / incomplete is
# kept under its tag and re-run up to RETRIES times as <tag>-r1, -r2. Counted passes go to runs/<CAMP>/counted.txt.
#   vc2_campaign.sh CAMP "3 5" [TRIALS=5] [RETRIES=2]       env: GNB_IMG (gNB image), ULS / DLS (wall seconds, default 240 / 240; DLS=0 = UL only)
# SINGLE_ATTACH=1: all N in sequence (every trial of the first N, then the next N), all trials of one N as passes on one attach
#   (user 2026-11-04). A pass that is not counted ends the attach; the next attach continues with the next trial number, up to
#   RETRIES x 5 failed attaches per N.
set -u
W=$(cd "$(dirname "$0")" && pwd)
if [ "${1:-}" = --check ]; then   # PASS_HOOK of vc2_run.sh: vc2_campaign.sh --check CAMP PASS_DIR -> exit 0 = counted
  CAMP=$2; R=$3; C=$W/runs/$CAMP; rel=${R#$W/runs/}
  log() { echo "[campaign $CAMP $(date +%T)] $*" | tee -a $C/campaign.log; }
  res=$(python3 $W/vc2_parse.py $R 2>&1); echo "$res" > $R.result.txt
  bad=""; echo "$res" | grep -q FREEZE && bad="FREEZE"
  # incomplete = a slice without delivered UL or DL (columns 3-4); the UL MAC column (2) is OCUDU's log only, "-" for the OAI gNB
  echo "$res" | grep -E "^[0-9]+ " | awk -F'|' '{print $3 "|" $4}' | grep -q " -  " && bad="$bad incomplete"
  if [ -z "$bad" ]; then echo "$rel" >> $C/counted.txt; log "$rel counted"; exit 0; fi
  x=$R-x$(date +%s); mv $R $x; mv $R.result.txt $x.result.txt; log "$rel NOT counted ($bad), kept as ${x#$W/runs/}"; exit 1
fi
CAMP=${1:?campaign name}; NS=${2:-"3 5"}; TRIALS=${3:-5}; RETRIES=${4:-2}
export UE_BUILD=${UE_BUILD:-$W/ue-bin}
C=$W/runs/$CAMP; mkdir -p $C
log() { echo "[campaign $CAMP $(date +%T)] $*" | tee -a $C/campaign.log; }
log "start: N in $NS, $TRIALS trials, $RETRIES retries, gNB ${GNB_IMG:-default}, UL ${ULS:-240} s DL ${DLS:-240} s, single attach ${SINGLE_ATTACH:-0}"
if [ "${SINGLE_ATTACH:-0}" = 1 ]; then
  for n in $NS; do
    a=0; fails=0
    while :; do
      k=$(( $(grep -c "^$CAMP/N$n-t" $C/counted.txt 2>/dev/null) + 1 ))
      [ $k -gt $TRIALS ] && break
      a=$((a + 1)); log "N=$n attach $a: trials $k-$TRIALS"
      PASS_PREFIX=$CAMP/N$n-t FIRST_PASS=$k PASSES=$((TRIALS - k + 1)) PASS_HOOK="$W/vc2_campaign.sh --check $CAMP" \
        $W/vc2_run.sh $CAMP/N$n-a$a $n ${ULS:-240} ${DLS:-240} > $C/N$n-a$a.stdout 2>&1; rc=$?
      log "N=$n attach $a ended (exit $rc)"
      for d in $C/N$n-t*; do   # a pass cut short (dead slice, crash) has no result: keep it aside
        case $d in *-x*) continue;; esac
        [ -d "$d" ] && [ ! -f "$d.result.txt" ] && { mv "$d" "$d-x$(date +%s)"; log "${d#$W/runs/} cut short, kept aside"; }
      done
      [ $rc = 0 ] || fails=$((fails + 1))
      [ $fails -gt $((RETRIES * 5)) ] && { log "N=$n: $fails failed attaches, giving up on this N"; break; }
    done
    python3 $W/vc2_fig7.py $C/fig7_ocudu $(sed "s#^#$W/runs/#" $C/counted.txt) > /dev/null 2>&1 \
      && python3 $W/vc2_fig7_cmp.py $C/fig7_vs_oai $C/fig7_ocudu.csv > /dev/null 2>&1 && log "N=$n complete, figure updated"
  done
  log "done: $(wc -l < $C/counted.txt) counted passes"
  exit 0
fi
for t in $(seq 1 $TRIALS); do
  for n in $NS; do
    grep -qE "^$CAMP/N$n-t$t(-r[0-9]+)?$" $C/counted.txt 2>/dev/null && continue   # resume: trial already counted
    [ -e $C/STOP ] && { log "STOP file found before N=$n trial $t: campaign stopped (rerun to resume)"; exit 0; }
    for a in $(seq 0 $RETRIES); do
      tag=$CAMP/N$n-t$t; [ $a -gt 0 ] && tag=$tag-r$a
      [ -e $W/runs/$tag ] && continue   # resume: this try already ran
      $W/vc2_run.sh $tag $n ${ULS:-240} ${DLS:-240} > $W/runs/$tag.stdout 2>&1; rc=$?
      res=$(python3 $W/vc2_parse.py $W/runs/$tag 2>&1); echo "$res" > $W/runs/$tag.result.txt
      bad=""; [ $rc != 0 ] && bad="exit $rc"
      echo "$res" | grep -q FREEZE && bad="$bad FREEZE"
      if [ "${DLS:-240}" -gt 0 ]; then echo "$res" | grep -E "^[0-9]+ " | grep -q " -  " && bad="$bad incomplete"
      else echo "$res" | grep -E "^[0-9]+ " | awk -F'|' '{print $2}' | grep -q " -  " && bad="$bad incomplete"; fi
      if [ -z "$bad" ]; then echo "$tag" >> $C/counted.txt; log "N=$n trial $t: $tag counted"; break; fi
      log "N=$n trial $t: $tag NOT counted ($bad)"
    done
  done
done
log "done: $(wc -l < $C/counted.txt) counted passes"
python3 $W/vc2_fig7.py $C/fig7_ocudu $(sed "s#^#$W/runs/#" $C/counted.txt) 2>&1 | tee -a $C/campaign.log
