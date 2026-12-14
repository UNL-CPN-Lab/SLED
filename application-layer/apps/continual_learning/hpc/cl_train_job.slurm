#!/bin/bash
# cl_train_job.slurm — the CL slice's learner on 2 V100s: GPU 0 trains YOLO12n online (each frame once), GPU 1 scores
# every checkpoint on held-out frames and writes the training report (cl_online_trainer.py train | score).
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
# Submitted by cl_hcc_up.sh --submit, from <HCC_ROOT>/code/hpc:   sbatch -A <HCC_ACCOUNT> cl_train_job.slurm
# The account is on the command line (site.env HCC_ACCOUNT), so it is not an #SBATCH line here.
#
#SBATCH --job-name=cl-train
#SBATCH --partition=gpu
#SBATCH --qos=short
#SBATCH --gres=gpu:v100:2
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=48G
#SBATCH --time=06:00:00
#SBATCH --output=logs/cl_train_%j.out

set -eo pipefail
CODE=${CL_CODE:-$SLURM_SUBMIT_DIR/..}
PY=$(python3 -c "import sys; sys.path.insert(0, '$CODE'); import config_cl as c; print(c.HCC_PYTHON)")
ROOT=$(python3 -c "import sys; sys.path.insert(0, '$CODE'); import config_cl as c; print(c.HCC_ROOT)")
export YOLO_OFFLINE=true YOLO_CONFIG_DIR=$ROOT/.ultralytics
read -ra GPUS <<< "${CUDA_VISIBLE_DEVICES//,/ }"
[ "${#GPUS[@]}" -ge 2 ] || { echo "need 2 GPUs, got '${CUDA_VISIBLE_DEVICES}'"; exit 1; }
echo "node=$(hostname) job=$SLURM_JOB_ID trainer GPU ${GPUS[0]} scorer GPU ${GPUS[1]}"
nvidia-smi -L || true
CUDA_VISIBLE_DEVICES=${GPUS[1]} "$PY" "$CODE/hpc/cl_online_trainer.py" score --root "$ROOT" --device 0 &
SCORER=$!
trap 'kill $SCORER 2>/dev/null || true' EXIT
CUDA_VISIBLE_DEVICES=${GPUS[0]} "$PY" "$CODE/hpc/cl_online_trainer.py" train --root "$ROOT" --device 0
