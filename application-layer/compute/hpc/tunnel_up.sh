#!/bin/bash
# tunnel_up.sh — open the workstation->HCC-GPU-node tunnel and health-check it.
#
#   workstation:0.0.0.0:LOCAL_PORT ──ssh──> login1 ──plain TCP──> <node>:9300
#
# Binds 0.0.0.0 (not 127.0.0.1) because yolo-srv runs inside the core
# container's netns, where 127.0.0.1 is NOT the host — the container reaches
# the tunnel via the HOST's IP on the docker bridge (10.55.0.1 on the rfsim
# net), so the listener must accept non-loopback connections.
#
# Usage: ./tunnel_up.sh [LOCAL_PORT]      (default 9300)
# Re-run freely: kills any previous tunnel on that port first. After the SLURM
# job moves to a new node (resubmit), just re-run — it re-reads server_node.txt.
set -euo pipefail
LOCAL_PORT=${1:-9300}
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/../../common/site_env.sh"
site_need HCC_USER HCC_ACCOUNT
H=$HCC_SSH_HOST

ssh -O check "$H" >/dev/null 2>&1 || {
  echo "NO AUTHENTICATED SSH MASTER to HCC. Run:  ssh $H   (Duo), then rerun."
  exit 1
}

read -r NODE PORT JOBID < <(ssh "$H" 'cat ~/yolo_edge/server_node.txt') || {
  echo "no ~/yolo_edge/server_node.txt on HCC — is the sbatch job running?"
  echo "check: ssh $H 'squeue -u $HCC_USER -n yolo-edge'"
  exit 1
}
STATE=$(ssh "$H" "squeue -j $JOBID -h -o %T" 2>/dev/null || true)
[ "$STATE" = "RUNNING" ] || {
  echo "job $JOBID is '${STATE:-gone}' (server_node.txt is stale) — resubmit:"
  echo "  ssh $H 'cd ~/yolo_edge && sbatch -A $HCC_ACCOUNT yolo_job.slurm'"
  exit 1
}
echo "server: node=$NODE port=$PORT job=$JOBID (RUNNING)"

# replace any previous tunnel on this local port
# Release whatever holds the port, in BOTH shapes it can take:
#  - a standalone `ssh -f -N -L ...` process (the pkill below finds it), and
#  - a forward carried inside the ControlMaster mux, whose command line contains no `-L` at
#    all, so the pkill cannot see it. Never kill the process holding the port in that case:
#    it IS the ControlMaster, and killing it severs every HCC session.
#
# `ssh -O cancel` needs the EXACT spec that was established, far-end host included — and by
# the time we rebuild, server_node.txt already names the NEW node. So the spec is recorded
# when it is created and read back here. Without this, a Slurm job expiring mid-campaign
# leaves the stale forward holding the port, the bind below fails, and the rebuild reports
# FAILED while the node file looks perfectly correct.
STATE_DIR=${XDG_RUNTIME_DIR:-/tmp}/hcc_tunnel
mkdir -p "$STATE_DIR"
PREV_SPEC_FILE=$STATE_DIR/forward_$LOCAL_PORT
if [ -s "$PREV_SPEC_FILE" ]; then
  ssh -O cancel -L "$(cat "$PREV_SPEC_FILE")" "$H" 2>/dev/null || true
fi
ssh -O cancel -L "0.0.0.0:$LOCAL_PORT:$NODE:$PORT" "$H" 2>/dev/null || true
pkill -f "ssh .*-L 0.0.0.0:$LOCAL_PORT:" 2>/dev/null || true
sleep 0.5
ssh -f -N -L "0.0.0.0:$LOCAL_PORT:$NODE:$PORT" "$H"
# remember the exact spec so the NEXT rebuild can cancel it — by then server_node.txt names
# a different node and this is the only record of what is actually holding the port.
echo "0.0.0.0:$LOCAL_PORT:$NODE:$PORT" > "$PREV_SPEC_FILE"
sleep 1

# health check: one tiny JPEG through the full path, print the timing
python3 "$HERE/probe_offload.py" --host 127.0.0.1 --port "$LOCAL_PORT" || {
  echo "TUNNEL UP but probe FAILED — check job log: ssh $H 'tail ~/yolo_edge/logs/yolo_edge_${JOBID}.out'"
  exit 1
}
echo "TUNNEL READY on 0.0.0.0:$LOCAL_PORT"
echo "point the server at it:  --infer-backend tcp://10.55.0.1:$LOCAL_PORT   (from inside the core netns)"
echo "                         --infer-backend tcp://127.0.0.1:$LOCAL_PORT   (from the host)"
echo "tear down:               pkill -f 'ssh .*-L 0.0.0.0:$LOCAL_PORT:'; ssh $H 'scancel $JOBID'"
