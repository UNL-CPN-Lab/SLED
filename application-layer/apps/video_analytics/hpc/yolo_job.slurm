#!/bin/bash
# yolo_job.slurm — persistent YOLO inference server on an HCC GPU node.
#
# Submit (from ~/yolo_edge on swan login):
#   sbatch -A <HCC_ACCOUNT> yolo_job.slurm                       # any free GPU (backfill-friendly)
#   sbatch -A <HCC_ACCOUNT> --gres=gpu:l40s:1 yolo_job.slurm     # force a newer/faster GPU tier
# The account goes on the command line (site.env HCC_ACCOUNT); stage_to_hcc.sh prints the exact line.
# The python and weights paths come from ~/yolo_edge/site.env, which stage_to_hcc.sh writes.
#
# Writes "<node> <port> <jobid>" to ~/yolo_edge/server_node.txt once the server
# is up — tunnel_up.sh on the workstation reads that to open the SSH -L tunnel.
# qos short caps walltime at 6h; the job simply ends then (workstation counts
# remote_failures and the tunnel dies) — resubmit + re-tunnel to continue.
#
#SBATCH --job-name=yolo-edge
#SBATCH --partition=gpu
#SBATCH --qos=short
#SBATCH --gres=gpu:v100:1
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=4
#SBATCH --mem=16G
#SBATCH --time=04:00:00
#SBATCH --output=logs/yolo_edge_%j.out

set -eo pipefail
PORT=${HCC_INFER_PORT:-9300}
[ -f "$HOME/yolo_edge/site.env" ] && . "$HOME/yolo_edge/site.env"
ENVPY=${HCC_PYTHON:?run stage_to_hcc.sh first: it writes ~/yolo_edge/site.env}
MODEL=${YOLO_W:-${HCC_YOLO_WEIGHTS:?run stage_to_hcc.sh first}}
mkdir -p "$HOME/yolo_edge/logs"

echo "$(hostname) $PORT $SLURM_JOB_ID" > "$HOME/yolo_edge/server_node.txt"
echo "node=$(hostname) port=$PORT job=$SLURM_JOB_ID gpu=$CUDA_VISIBLE_DEVICES"
nvidia-smi -L || true

exec "$ENVPY" "$HOME/yolo_edge/hcc_infer_server.py" \
    --port "$PORT" --model "$MODEL" \
    --csv "$HOME/yolo_edge/logs/hcc_infer_${SLURM_JOB_ID}.csv"
