#!/bin/bash
# stage_to_hcc.sh — copy the offload kit to HCC (~/yolo_edge) over the SSH mux.
# Prereq: an authenticated master — run `ssh <HCC_SSH_HOST>` once (password + Duo) first.
# Site values (account, paths) come from ../../site.env; the HCC keys are copied along as ~/yolo_edge/site.env,
# which yolo_job.slurm reads on the node.
# Idempotent; rerun after editing hcc_infer_server.py or yolo_job.slurm.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/../../common/site_env.sh"
site_need HCC_ACCOUNT HCC_WORK
H=$HCC_SSH_HOST

ssh -O check "$H" >/dev/null 2>&1 || {
  echo "NO AUTHENTICATED SSH MASTER to HCC."
  echo "Run:  ssh $H   (password + Duo), leave it or exit — the mux persists — then rerun this."
  exit 1
}

ssh "$H" 'mkdir -p ~/yolo_edge/logs'
scp "$HERE/hcc_infer_server.py" "$HERE/yolo_job.slurm" "$H":'~/yolo_edge/'
printf "HCC_PYTHON='%s'\nHCC_YOLO_WEIGHTS='%s'\n" "$HCC_PYTHON" "$HCC_YOLO_WEIGHTS" | ssh "$H" 'cat > ~/yolo_edge/site.env'
ssh "$H" "ls -la ~/yolo_edge/ | head; echo "--- env sanity:"; \
  $HCC_PYTHON -c 'import torch,ultralytics; \
  print(\"torch\", torch.__version__, \"| ultralytics\", ultralytics.__version__)'; \
  ls -la $HCC_YOLO_WEIGHTS"
echo "STAGED. Submit with:  ssh $H 'cd ~/yolo_edge && sbatch -A $HCC_ACCOUNT yolo_job.slurm'"
