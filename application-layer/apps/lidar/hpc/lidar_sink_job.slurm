#!/bin/bash
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# lidar_sink_job.slurm — the LiDAR Transfer sink (lidar_sink.py serve) on an HPC node, HCC or NERSC (not used in the
# paper). Submitted by lidar_hpc_up.sh <site> --submit from ~/sled_hpc/lidar/. The account, the qos and the partition
# or constraint differ per site, so they come on the sbatch line, not here. CPU only, standard-library Python.
# Writes "<node> <port> <jobid>" to server_node.txt; the bring-up script opens the tunnel to that node and port.
# The scans are stored under LIDAR_SINK_STORE, by default $PSCRATCH (NERSC) or $WORK (HCC) /sled_lidar_sink: about
# 110 MB per 120 s run at 7.5 Mbit/s. Set LIDAR_SINK_STORE=none to only acknowledge them.
#
#SBATCH --job-name=sled-lidar
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --mem=2G
#SBATCH --output=logs/lidar_sink_%j.out

set -eo pipefail
PORT=${SINK_PORT:?lidar_hpc_up.sh passes SINK_PORT (HPC_SINK_NODE_PORTS in config.py)}
STORE=${LIDAR_SINK_STORE:-${PSCRATCH:-${WORK:-$HOME}}/sled_lidar_sink}
PY=$(command -v python3) || { echo "no python3 on $(hostname)"; exit 1; }
mkdir -p logs
echo "$(hostname) $PORT $SLURM_JOB_ID" > server_node.txt
echo "node=$(hostname) port=$PORT job=$SLURM_JOB_ID python=$("$PY" --version 2>&1) store=$STORE"
exec "$PY" -u lidar_sink.py serve --port "$PORT" --store "$STORE"
