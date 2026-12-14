#!/bin/bash
# nersc_yolo_job.slurm — persistent YOLO inference server on a Perlmutter GPU node.
# NERSC sibling of yolo_job.slurm (HCC). Differences that matter:
#   * account on the command line (site.env NERSC_YOLO_ACCOUNT), constraint gpu, QOS shared —
#     near-immediate start, 4 h walltime, and a SHARED node (1 of 4 A100s) so we
#     charge a quarter node instead of a whole one for a 15 W inference load
#   * no prebuilt venv on scratch yet — uses the pytorch module and installs
#     ultralytics into ~/.local on first run (persists across jobs)
#   * writes server_node.txt into $HOME/yolo_edge like the HCC job, so the same
#     bring-up pattern (read node/port, open -L tunnel via the login mux) works
#
# Submit (from ~/yolo_edge on a Perlmutter login node):
#   sbatch -A <NERSC_YOLO_ACCOUNT> nersc_yolo_job.slurm
#
#SBATCH --job-name=yolo-edge
#SBATCH --constraint=gpu
#SBATCH --qos=shared
#SBATCH --gpus=1
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=32
#SBATCH --mem=55G
#SBATCH --time=24:00:00
#SBATCH --output=logs/yolo_edge_%j.out

set -eo pipefail
PORT=${NERSC_INFER_PORT:-9310}
MODEL=${YOLO_W:-$HOME/yolo_edge/yolo11n.pt}
mkdir -p "$HOME/yolo_edge/logs"

module load pytorch 2>/dev/null || module load pytorch/2.8.0
python -c 'import ultralytics' 2>/dev/null || pip install --user -q ultralytics

echo "$(hostname) $PORT $SLURM_JOB_ID" > "$HOME/yolo_edge/server_node.txt"
echo "node=$(hostname) port=$PORT job=$SLURM_JOB_ID gpu=$CUDA_VISIBLE_DEVICES"
nvidia-smi -L || true

exec python "$HOME/yolo_edge/hcc_infer_server.py" \
    --port "$PORT" --model "$MODEL" \
    --csv "$HOME/yolo_edge/logs/nersc_infer_${SLURM_JOB_ID}.csv"
