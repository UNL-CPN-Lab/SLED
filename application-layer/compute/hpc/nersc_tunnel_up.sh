#!/bin/bash
# nersc_tunnel_up.sh — open the workstation->NERSC-GPU-node tunnel and health-check it.
#
#   workstation:0.0.0.0:LOCAL_PORT ──ssh──> perlmutter login ──TCP──> <nid>:9310
#
# The DOE tier of Experiment 1 had no script: the only record of how port 9303 was ever
# built was one line in the 2026-08-25 session notes. This is the HCC tunnel_up.sh with
# the NERSC differences applied, so a campaign that rebuilds it daily can rely on it.
#
# Differences from the HCC one, all of them real:
#   * auth is an sshproxy certificate, good for ONE DAY and not extendable from here
#     (the client has no lifetime flag). Check it expires after you need it.
#   * the job is SCHEDULED, not on-demand: expect PENDING. --qos=shared, 24 h.
#   * remote port is 9310 (NERSC_INFER_PORT), local is 9303 by convention.
#   * no ControlMaster is assumed, so the forward is a standalone `ssh -f -N`.
#
# Usage: ./nersc_tunnel_up.sh [LOCAL_PORT]      (default 9303)
# Re-run freely: it kills any previous forward on that port first.
set -euo pipefail
LOCAL_PORT=${1:-9303}
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/../../common/site_env.sh"
site_need NERSC_USER NERSC_YOLO_ACCOUNT
H=$NERSC_SSH_HOST

# Certificate first — every other failure below is confusing if this is the real cause.
CERT=$HOME/.ssh/nersc-cert.pub
if [ -r "$CERT" ]; then
  EXP=$(ssh-keygen -L -f "$CERT" 2>/dev/null | awk '/Valid:/{print $NF}')
  echo "sshproxy certificate valid until: ${EXP:-unknown}"
else
  echo "NO sshproxy certificate at $CERT. Run:  $NERSC_SSHPROXY -u $NERSC_USER   (password+OTP as ONE string)"
  exit 1
fi

ssh -o BatchMode=yes "$H" true 2>/dev/null || {
  echo "cannot log in to nersc with the current certificate — has it expired? re-run $NERSC_SSHPROXY -u $NERSC_USER"
  exit 1
}

read -r NODE PORT JOBID < <(ssh -o BatchMode=yes "$H" 'cat ~/yolo_edge/server_node.txt') || {
  echo "no ~/yolo_edge/server_node.txt on NERSC — is the job running?"
  echo "submit: ssh $H 'cd ~/yolo_edge && sbatch -A $NERSC_YOLO_ACCOUNT nersc_yolo_job.slurm'"
  exit 1
}
STATE=$(ssh -o BatchMode=yes "$H" "squeue -j $JOBID -h -o %T" 2>/dev/null || true)
[ "$STATE" = "RUNNING" ] || {
  echo "job $JOBID is '${STATE:-gone}' — server_node.txt is STALE (it keeps the last job's node)."
  echo "check: ssh $H 'squeue -u \$USER'"
  exit 1
}
echo "server: node=$NODE port=$PORT job=$JOBID (RUNNING)"

# Replace any previous forward on this local port. Bind 0.0.0.0, not loopback: the gateway
# runs inside the core container's netns and reaches the host as 10.55.0.1, so a
# 127.0.0.1-only listener is invisible to it.
# Kill whatever OWNS the port, by pid from ss — do NOT pkill on a command-line pattern.
# Two reasons, both hit on 2026-09-21: a pattern like "ssh .*-L 0.0.0.0:9303:" also matches
# the shell that is running this script, so it kills itself; and a forward left over from a
# previous day keeps the listening socket, so the NEW forward silently fails to bind and
# every connection is routed to the dead node while the port still looks healthy.
for pid in $(ss -ltnp 2>/dev/null | grep ":$LOCAL_PORT " | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u); do
  echo "  releasing port $LOCAL_PORT held by pid $pid"
  kill "$pid" 2>/dev/null || true
done
sleep 1
ssh -f -N -L "0.0.0.0:$LOCAL_PORT:$NODE:$PORT" "$H"
sleep 1

python3 "$HERE/probe_offload.py" --host 127.0.0.1 --port "$LOCAL_PORT" || {
  echo "TUNNEL UP but probe FAILED — the server may still be loading the model."
  echo "  watch:  ssh $H 'tail -f ~/yolo_edge/logs/yolo_edge_${JOBID}.out'   (wait for LISTENING)"
  exit 1
}
echo "TUNNEL READY on 0.0.0.0:$LOCAL_PORT"
echo "point the gateway at it:  --infer-backend tcp://10.55.0.1:$LOCAL_PORT"
echo "tear down:                pkill -f 'ssh .*-L 0.0.0.0:$LOCAL_PORT:'; ssh $H 'scancel $JOBID'"
