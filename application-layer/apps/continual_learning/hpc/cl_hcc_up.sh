#!/usr/bin/env bash
# cl_hcc_up.sh — bring the CL slice's HCC side up or down, from the workstation.
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
#
#   ./cl_hcc_up.sh            copy code (+ models if missing), check both jobs, open the tunnel, probe the labeller
#   ./cl_hcc_up.sh --submit   the same, and submit cl_label_job + cl_train_job if they are not running (2 x V100 each)
#   ./cl_hcc_up.sh --status   both jobs, and the latest training report
#   ./cl_hcc_up.sh --down     close the tunnel and cancel both jobs
#
#   workstation 0.0.0.0:9302 ──ssh <HCC_SSH_HOST>──> <labeller node>:9302   (the camera server's "hcc" tier: tcp://10.55.0.1:9302)
#
# Needs a live HCC ControlMaster (`ssh <HCC_SSH_HOST>` once: password + Duo, ~8 h). Account and paths: the HCC_*
# keys of app_layer/site.env; they are copied to HCC next to config_cl.py, where the jobs read them. Every ssh here is BatchMode: an expired
# login is reported, never worked around. Same tunnel pattern as compute/hpc/tunnel_up.sh.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
CLD="$(dirname "$HERE")"
APP="$(dirname "$(dirname "$CLD")")"   # app_layer/
cfg() { python3 -B -c "import sys; sys.path.insert(0, '$CLD'); import config_cl as c; print(c.$1)"; }
. "$APP/common/site_env.sh"; site_need HCC_SSH_HOST HCC_ACCOUNT HCC_WORK
ROOT=$(cfg HCC_ROOT); PY=$(cfg HCC_PYTHON); PORT=$(cfg LABEL_PORT); LOCAL=$(cfg WORKSTATION_TUNNEL_PORT)
H=$HCC_SSH_HOST
SSH="ssh -o BatchMode=yes $H"
$SSH true 2>/dev/null || { echo "no HCC login: run 'ssh $H' once (password + Duo), then re-run"; exit 1; }

STATE=$HOME/.cache/hcc_forward_$LOCAL      # the forward we added through the ssh ControlMaster
release_port() {   # NEVER kill the ControlMaster: with ControlMaster auto + ControlPersist the forward can live inside
                   # the master, and killing it logs the user out (HCC: password + Duo again). Cancel via -O cancel.
  MPID=$(ssh -O check "$H" 2>&1 | grep -oE 'pid=[0-9]+' | cut -d= -f2)
  if [ -s "$STATE" ] && [ -n "$MPID" ]; then ssh -O cancel -L "$(cat "$STATE")" "$H" 2>/dev/null; fi
  rm -f "$STATE"
  for pid in $(ss -ltnp 2>/dev/null | grep ":$LOCAL " | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u); do
    if [ "$pid" = "$MPID" ]; then echo "  port $LOCAL is held by the ssh ControlMaster ($pid): not killing it"; continue; fi
    echo "  releasing port $LOCAL held by pid $pid"; kill "$pid" 2>/dev/null || true
  done
}
open_forward() {   # through the ControlMaster when there is one (no new login), else a standalone forward
  SPEC="0.0.0.0:$LOCAL:$1:$2"
  if ssh -O check "$H" >/dev/null 2>&1; then ssh -O forward -L "$SPEC" "$H" && { mkdir -p "$(dirname "$STATE")"; echo "$SPEC" > "$STATE"; }
  else ssh -o BatchMode=yes -f -N -o ExitOnForwardFailure=yes -L "$SPEC" "$H"; fi
}
jobid() { $SSH "squeue -u \$USER -n $1 -h -o %i" 2>/dev/null | head -1; }
state() { $SSH "squeue -j $1 -h -o %T" 2>/dev/null || true; }

case "${1:-}" in
  --down)
    release_port
    for n in cl-label cl-train; do J=$(jobid $n); [ -n "$J" ] && { $SSH "scancel $J"; echo "cancelled $n ($J)"; }; done
    exit 0 ;;
  --status)
    $SSH "squeue -u \$USER -n cl-label,cl-train -o '%.10i %.9j %.8T %.10M %R'; echo; cat $ROOT/reports/latest_report.json 2>/dev/null | head -40; cat $ROOT/reports/trainer_stats.json 2>/dev/null"
    exit 0 ;;
esac

echo "copying code to $H:$ROOT/code"
$SSH "mkdir -p $ROOT/code/hpc/logs $ROOT/models"
scp -q -o BatchMode=yes "$CLD/config_cl.py" "$CLD/cl_policy.py" "$APP/common/site_env.py" "$H:$ROOT/code/"
printf "%s='%s'\n" HCC_SSH_HOST "$HCC_SSH_HOST" HCC_ACCOUNT "$HCC_ACCOUNT" HCC_PARTITION "$HCC_PARTITION" HCC_QOS "$HCC_QOS" \
  HCC_CL_ROOT "$HCC_CL_ROOT" HCC_PYTHON "$HCC_PYTHON" | $SSH "cat > $ROOT/code/site.env"
scp -q -o BatchMode=yes "$HERE/cl_label_server.py" "$HERE/cl_online_trainer.py" "$HERE/cl_label_job.slurm" \
    "$HERE/cl_train_job.slurm" "$H:$ROOT/code/hpc/"
if ! $SSH "test -s $ROOT/models/$(cfg TEACHER_MODEL)"; then
  echo "copying the teacher (best_weed.pt, 119 MB)"
  scp -q -o BatchMode=yes "$CLD/models/best_weed.pt" "$H:$ROOT/models/$(cfg TEACHER_MODEL)"
fi
if ! $SSH "test -s $ROOT/models/$(cfg STUDENT_INIT)"; then
  echo "fetching $(cfg STUDENT_INIT) (COCO) on the HCC login node"
  $SSH "cd $ROOT/models && $PY -c \"from ultralytics.utils.downloads import attempt_download_asset as d; print(d('$(cfg STUDENT_INIT)'))\""
fi

for n in cl-label cl-train; do
  if [ -z "$(jobid $n)" ]; then
    [ "${1:-}" = "--submit" ] || { echo "no $n job. Submit both (2 x V100 each, up to 6 h):  $0 --submit"; exit 1; }
    f=$([ $n = cl-label ] && echo cl_label_job.slurm || echo cl_train_job.slurm)
    $SSH "cd $ROOT/code/hpc && sbatch -A $HCC_ACCOUNT $f"
  fi
done
LJ=$(jobid cl-label)
echo "waiting for cl-label ($LJ) to run"
for _ in $(seq 1 120); do S=$(state "$LJ"); [ "$S" = RUNNING ] && break; [ -z "$S" ] && { echo "cl-label gone: ssh $H 'cat $ROOT/code/hpc/logs/cl_label_$LJ.out'"; exit 1; }; sleep 5; done
[ "$S" = RUNNING ] || { echo "cl-label still $S after 10 min; re-run later"; exit 1; }
for _ in $(seq 1 60); do
  read -r NODE NPORT NJOB < <($SSH "cat $ROOT/label_node.txt" 2>/dev/null || echo "- - -") || true
  [ "${NJOB:-}" = "$LJ" ] && break; sleep 5
done
[ "${NJOB:-}" = "$LJ" ] || { echo "label_node.txt does not name job $LJ yet"; exit 1; }
echo "labeller: node=$NODE port=$NPORT job=$LJ; trainer job: $(jobid cl-train) ($(state "$(jobid cl-train)"))"
release_port; sleep 1
open_forward "$NODE" "$NPORT" || { echo "could not open the forward"; exit 1; }
for _ in $(seq 1 36); do      # YOLO12x loads on 2 GPUs first
  if python3 -B "$HERE/cl_label_server.py" probe --host 127.0.0.1 --port "$LOCAL" 2>/dev/null; then
    echo "CL labeller READY: camera server tier 'hcc' (tcp://10.55.0.1:$LOCAL).  status: $0 --status   down: $0 --down"
    exit 0
  fi
  sleep 5
done
echo "tunnel up but the labeller does not answer: ssh $H 'tail $ROOT/code/hpc/logs/cl_label_$LJ.out'"; exit 1
