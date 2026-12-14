#!/bin/bash
# cl_label_job.slurm — the CL slice's labeller: YOLO12x on 2 V100s, every camera frame (cl_label_server.py).
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
# Shape of compute/hpc/yolo_job.slurm (partition gpu, qos short = 6 h max, 16 CPUs per user),
# with 2 V100s. Submitted by cl_hcc_up.sh --submit, from <HCC_ROOT>/code/hpc:   sbatch -A <HCC_ACCOUNT> cl_label_job.slurm
# The account is on the command line (site.env HCC_ACCOUNT), so it is not an #SBATCH line here.
#
#SBATCH --job-name=cl-label
#SBATCH --partition=gpu
#SBATCH --qos=short
#SBATCH --gres=gpu:v100:2
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=32G
#SBATCH --time=06:00:00
#SBATCH --output=logs/cl_label_%j.out

set -eo pipefail
CODE=${CL_CODE:-$SLURM_SUBMIT_DIR/..}
PY=$(python3 -c "import sys; sys.path.insert(0, '$CODE'); import config_cl as c; print(c.HCC_PYTHON)")
ROOT=$(python3 -c "import sys; sys.path.insert(0, '$CODE'); import config_cl as c; print(c.HCC_ROOT)")
PORT=$(python3 -c "import sys; sys.path.insert(0, '$CODE'); import config_cl as c; print(c.LABEL_PORT)")
export YOLO_OFFLINE=true YOLO_CONFIG_DIR=$ROOT/.ultralytics
echo "node=$(hostname) port=$PORT job=$SLURM_JOB_ID gpus=$CUDA_VISIBLE_DEVICES"
nvidia-smi -L || true
echo "$(hostname) $PORT $SLURM_JOB_ID" > "$ROOT/label_node.txt"
exec "$PY" "$CODE/hpc/cl_label_server.py" serve --root "$ROOT" --port "$PORT" --devices 0,1
