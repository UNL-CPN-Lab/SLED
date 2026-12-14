#!/bin/bash
# iq_nersc_job.slurm — the IQ slice's NERSC worker: stores every recording on $PSCRATCH and computes its signal report.
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
# Shape of app_layer/compute/hpc/nersc_yolo_job.slurm (-q shared, 1 GPU, 32 cores, 55G: a quarter node) with
# the account on the command line (site.env NERSC_ACCOUNT). The report needs only numpy today; the GPU is there for the
# CSI model that will replace it. Submitted ahead of a session (scheduled tier), by iq_nersc_up.sh --submit:
#   ssh <NERSC_SSH_HOST> 'cd ~/iq_slice/hpc && sbatch -A <NERSC_ACCOUNT> iq_nersc_job.slurm'
# It bills for as long as it runs. Cancel when the session ends:  ./iq_nersc_up.sh --down
#
#SBATCH --job-name=iq-nersc
#SBATCH --constraint=gpu
#SBATCH --qos=shared
#SBATCH --gpus=1
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=32
#SBATCH --mem=55G
#SBATCH --time=12:00:00
#SBATCH --output=logs/iq_nersc_%j.out

set -eo pipefail
CODE=${IQ_CODE:-$HOME/iq_slice}
PORT=${IQ_NERSC_PORT:-$(python3 -c "import sys; sys.path.insert(0, '$CODE'); import config_iq as c; print(c.NERSC_REMOTE_PORT)" 2>/dev/null || echo 9531)}
module load python
python -c 'import numpy' || { echo "numpy missing in the python module"; exit 1; }
echo "$(hostname) $PORT $SLURM_JOB_ID" > "$CODE/server_node.txt"
echo "node=$(hostname) port=$PORT job=$SLURM_JOB_ID"
exec python "$CODE/hpc/iq_nersc.py" serve --port "$PORT"
