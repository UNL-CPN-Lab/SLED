#!/bin/bash
# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# sink_up.sh — the HPC end of Bulk Transfer or LiDAR Transfer (apps/<app>/hpc/), from the workstation. Not used in
# the paper. Called through apps/bulk_transfer/hpc/bulk_hpc_up.sh and apps/lidar/hpc/lidar_hpc_up.sh.
#
#   sink_up.sh <bulk_transfer|lidar> <hcc|nersc>             check the job once; if it RUNS, open the tunnel and test it
#   sink_up.sh <bulk_transfer|lidar> <hcc|nersc> --submit    copy the files to ~/<HPC_SINK_DIR>/<app>/ and submit the
#                                                            job (it bills while it runs); rerun without a flag once RUNNING
#   sink_up.sh <bulk_transfer|lidar> <hcc|nersc> --status    the job's squeue line
#   sink_up.sh <bulk_transfer|lidar> <hcc|nersc> --down      close the tunnel and cancel the job
#
#   docker host 0.0.0.0:<tunnel port> ──ssh <site>──> <node>:<node port>
#   ports: HPC_SINKS (tunnel) and HPC_SINK_NODE_PORTS (node) in config.py. 0.0.0.0, not 127.0.0.1, because the
#   servers run in the core container's network and reach the docker host at its bridge address.
#
# Log in yourself first: HCC is `ssh <HCC_SSH_HOST>` (password + Duo), NERSC the daily sshproxy certificate. Every
# remote step here is ONE ssh command through that login. Nothing waits in a loop or retries: if a step fails, the
# script stops and says what to check.
set -euo pipefail
APP=${1:-}; SITE=${2:-}; MODE=${3:-}
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
. "$ROOT/common/site_env.sh"
case "$APP" in
  bulk_transfer) FILES="bulk_sink_job.slurm"; JOB=bulk_sink_job.slurm ;;
  lidar)         FILES="lidar_sink_job.slurm lidar_sink.py"; JOB=lidar_sink_job.slurm ;;
  *) echo "usage: $0 <bulk_transfer|lidar> <hcc|nersc> [--submit | --status | --down]"; exit 2 ;;
esac
cfg() { (cd "$ROOT" && python3 -B -c "import config; $1"); }
case "$SITE" in hcc|nersc) ;; *) echo "site must be hcc or nersc"; exit 2 ;; esac
LOCAL=$(cfg "print(config.hpc_sink('$APP', '$SITE')[1])")
HOSTSIDE=$(cfg "print(config.hpc_sink('$APP', '$SITE')[0])")    # the docker host as the core container sees it
NODEPORT=$(cfg "print(config.HPC_SINK_NODE_PORTS['$APP'])")
DIR=$(cfg "print(config.HPC_SINK_DIR)")/$APP
NAME=sled-$APP

if [ "$SITE" = hcc ]; then
  site_need HCC_ACCOUNT
  H=$HCC_SSH_HOST
  ssh -O check "$H" >/dev/null 2>&1 || { echo "no ssh session to HCC: run  ssh $H  (password + Duo), then rerun"; exit 1; }
  SBATCH="sbatch -A $HCC_ACCOUNT --qos=${HCC_QOS:-short} --time=04:00:00"
else
  site_need NERSC_ACCOUNT
  H=$NERSC_SSH_HOST
  ACCOUNT=${NERSC_CPU_ACCOUNT:-${NERSC_ACCOUNT%_g}}     # a CPU job is charged to the account without the _g
  SBATCH="sbatch -A $ACCOUNT -C cpu --qos=shared --time=04:00:00"
fi
SSH="ssh -o BatchMode=yes $H"
$SSH true 2>/dev/null || { echo "cannot run a command on $SITE ($H): log in / renew the certificate yourself, then rerun"; exit 1; }

job() { $SSH "squeue -u \$USER -n $NAME -h -o '%i %T %N'" | head -1; }
STATE_FILE=${XDG_RUNTIME_DIR:-/tmp}/sled_hpc_forward_$LOCAL    # the forward this script opened, to cancel it later
close_tunnel() {
  if [ -s "$STATE_FILE" ]; then ssh -O cancel -L "$(cat "$STATE_FILE")" "$H" 2>/dev/null || true; fi
  pkill -f "ssh .*-L 0.0.0.0:$LOCAL:" 2>/dev/null || true
  rm -f "$STATE_FILE"
}

case "$MODE" in
  --status)
    J=$(job); echo "${J:-no $NAME job on $SITE}"; exit 0 ;;
  --down)
    close_tunnel
    J=$(job)
    if [ -n "$J" ]; then $SSH "scancel ${J%% *}"; echo "tunnel closed, job ${J%% *} cancelled"; else echo "tunnel closed, no $NAME job"; fi
    exit 0 ;;
  --submit)
    J=$(job)
    if [ -n "$J" ]; then echo "a $NAME job is already there: $J"; exit 0; fi
    $SSH "mkdir -p ~/$DIR/logs"
    for f in $FILES; do scp -q -o BatchMode=yes "$ROOT/apps/$APP/hpc/$f" "$H:$DIR/"; done
    $SSH "cd ~/$DIR && rm -f server_node.txt && $SBATCH --export=ALL,SINK_PORT=$NODEPORT $JOB"
    echo "submitted. Once it RUNS (check: $0 $APP $SITE --status), run:  $0 $APP $SITE"
    exit 0 ;;
  "") ;;
  *) echo "unknown option $MODE"; exit 2 ;;
esac

J=$(job)
[ -n "$J" ] || { echo "no $NAME job on $SITE: submit one with  $0 $APP $SITE --submit"; exit 1; }
read -r JOBID STATE _ <<< "$J"
[ "$STATE" = RUNNING ] || { echo "job $JOBID is $STATE: rerun this once it RUNS"; exit 1; }
read -r NODE PORT FILEJOB < <($SSH "cat ~/$DIR/server_node.txt" 2>/dev/null) || true
[ "${FILEJOB:-}" = "$JOBID" ] || { echo "job $JOBID runs but has not written ~/$DIR/server_node.txt yet (see ~/$DIR/logs/): rerun shortly"; exit 1; }

close_tunnel
SPEC="0.0.0.0:$LOCAL:$NODE:$PORT"
ssh -o BatchMode=yes -o ExitOnForwardFailure=yes -f -N -L "$SPEC" "$H"
echo "$SPEC" > "$STATE_FILE"
sleep 1
echo "job $JOBID on $NODE:$PORT, tunnel 0.0.0.0:$LOCAL"

if [ "$APP" = lidar ]; then
  python3 -B "$ROOT/apps/lidar/hpc/lidar_sink.py" ping --host 127.0.0.1 --port "$LOCAL" \
    || { echo "tunnel up but the sink does not answer: ssh $H 'tail ~/$DIR/logs/lidar_sink_$JOBID.out'"; exit 1; }
  echo "READY: set LIDAR_SERVER_TIER = \"$SITE\" in config.py, then ./server.sh as usual"
else
  CORE_CONTAINER=$(cfg "print(config.CORE_CONTAINER)")
  if command -v iperf3 >/dev/null; then PROBE="iperf3 -c 127.0.0.1 -p $LOCAL -t 2"
  elif docker inspect -f '{{.State.Running}}' "$CORE_CONTAINER" 2>/dev/null | grep -q true; then
    PROBE="docker exec $CORE_CONTAINER iperf3 -c $HOSTSIDE -p $LOCAL -t 2"
  else
    echo "tunnel up, NOT tested: no iperf3 on this host and $CORE_CONTAINER is not running"; exit 0
  fi
  $PROBE >/dev/null 2>&1 \
    || { echo "tunnel up but iperf3 on the node does not answer ($PROBE): ssh $H 'tail ~/$DIR/logs/bulk_sink_$JOBID.out'"; exit 1; }
  echo "iperf3 on $NODE answers (2 s test through the tunnel)"
  echo "READY: set BULK_SERVER_TIER = \"$SITE\" in config.py, then ./server.sh as usual"
fi
echo "stop: $0 $APP $SITE --down"
