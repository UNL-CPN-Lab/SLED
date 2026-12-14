#!/bin/bash
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# bulk_sink_job.slurm — iperf3 server for the Bulk Transfer app on an HPC node, HCC or NERSC (not used in the paper).
# Submitted by bulk_hpc_up.sh <site> --submit from ~/sled_hpc/bulk_transfer/. The account, the qos and the partition
# or constraint differ per site, so they come on the sbatch line, not here. CPU only: an iperf3 server needs no GPU.
# Writes "<node> <port> <jobid>" to server_node.txt; the bring-up script opens the tunnel to that node and port.
#
#SBATCH --job-name=sled-bulk_transfer
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --mem=2G
#SBATCH --output=logs/bulk_sink_%j.out

set -eo pipefail
PORT=${SINK_PORT:?bulk_hpc_up.sh passes SINK_PORT (HPC_SINK_NODE_PORTS in config.py)}
command -v iperf3 >/dev/null || {
  echo "no iperf3 on $(hostname): install it (for example conda install -c conda-forge iperf) and put it on PATH"
  exit 1
}
mkdir -p logs
echo "$(hostname) $PORT $SLURM_JOB_ID" > server_node.txt
echo "node=$(hostname) port=$PORT job=$SLURM_JOB_ID $(iperf3 --version 2>&1 | head -1)"
exec iperf3 -s -p "$PORT" --logfile "logs/bulk_iperf_${SLURM_JOB_ID}.log"
