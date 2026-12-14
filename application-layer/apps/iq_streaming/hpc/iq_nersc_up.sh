#!/usr/bin/env bash
# iq_nersc_up.sh — bring up the IQ slice's NERSC tier from the workstation.
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
#
#   ./iq_nersc_up.sh            copy the code to NERSC, check the worker job, open the tunnel, ping the worker
#   ./iq_nersc_up.sh --submit   the same, and submit iq_nersc_job.slurm if no worker job exists (BILLS while it runs)
#   ./iq_nersc_up.sh --down     close the tunnel and cancel the worker job
#
#   workstation 0.0.0.0:9530 ──ssh──> perlmutter login ──TCP──> <node>:9531      (ports from config_iq.py)
#
# Needs the daily sshproxy certificate (<NERSC_SSHPROXY> -u <NERSC_USER>; password+OTP as ONE string); account and
# paths are the NERSC_* keys of app_layer/site.env, copied to NERSC next to config_iq.py for the job. Every ssh is BatchMode:
# an expired certificate is reported, never worked around. The tunnel binds 0.0.0.0 because the IQ server runs in
# the core container's netns and reaches the host as 10.55.0.1. Same pattern as compute/hpc/nersc_tunnel_up.sh.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
IQ="$(dirname "$HERE")"
. "$IQ/../../common/site_env.sh"; site_need NERSC_SSH_HOST NERSC_USER NERSC_ACCOUNT NERSC_PROJECT_DIR
H=$NERSC_SSH_HOST
cfg() { python3 -B -c "import sys; sys.path.insert(0, '$IQ'); import config_iq as c; print(c.$1)"; }
LOCAL_PORT=$(cfg NERSC_BACKEND | sed 's/.*://')
REMOTE_PORT=$(cfg NERSC_REMOTE_PORT)
CODE=$(cfg NERSC_CODE_DIR)
SSH="ssh -o BatchMode=yes $H"

STATE=$HOME/.cache/nersc_forward_$LOCAL_PORT      # the forward we added through the ssh ControlMaster
release_port() {   # NEVER kill the ControlMaster: with ControlMaster auto + ControlPersist the forward can live inside
                   # the master, and killing it logs the user out (HCC: password + Duo again). Cancel via -O cancel.
  MPID=$(ssh -O check "$H" 2>&1 | grep -oE 'pid=[0-9]+' | cut -d= -f2)
  if [ -s "$STATE" ] && [ -n "$MPID" ]; then ssh -O cancel -L "$(cat "$STATE")" "$H" 2>/dev/null; fi
  rm -f "$STATE"
  for pid in $(ss -ltnp 2>/dev/null | grep ":$LOCAL_PORT " | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u); do
    if [ "$pid" = "$MPID" ]; then echo "  port $LOCAL_PORT is held by the ssh ControlMaster ($pid): not killing it"; continue; fi
    echo "  releasing port $LOCAL_PORT held by pid $pid"; kill "$pid" 2>/dev/null || true
  done
}
open_forward() {   # through the ControlMaster when there is one (no new login), else a standalone forward
  SPEC="0.0.0.0:$LOCAL_PORT:$1:$2"
  if ssh -O check "$H" >/dev/null 2>&1; then ssh -O forward -L "$SPEC" "$H" && { mkdir -p "$(dirname "$STATE")"; echo "$SPEC" > "$STATE"; }
  else ssh -o BatchMode=yes -f -N -o ExitOnForwardFailure=yes -L "$SPEC" "$H"; fi
}

CERT=$HOME/.ssh/nersc-cert.pub
if [ -r "$CERT" ]; then
  echo "sshproxy certificate valid until: $(ssh-keygen -L -f "$CERT" 2>/dev/null | awk '/Valid:/{print $NF}')"
else
  echo "NO sshproxy certificate at $CERT. Run:  $NERSC_SSHPROXY -u $NERSC_USER   (password+OTP as ONE string)"; exit 1
fi
$SSH true 2>/dev/null || { echo "cannot log in to $H: has the certificate expired? re-run $NERSC_SSHPROXY -u $NERSC_USER"; exit 1; }

job() { $SSH "squeue -u \$USER -n iq-nersc -h -o '%i %T'" 2>/dev/null | head -1; }

if [ "${1:-}" = "--down" ]; then
  release_port
  J=$(job); [ -n "$J" ] && { $SSH "scancel ${J%% *}"; echo "cancelled job ${J%% *}"; } || echo "no iq-nersc job"
  exit 0
fi

echo "copying the code to $H:~/$CODE"
$SSH "mkdir -p ~/$CODE/tools ~/$CODE/hpc/logs"
scp -q -o BatchMode=yes "$IQ/config_iq.py" "$IQ/signal_report.py" "$IQ/../../common/site_env.py" "$H:$CODE/"
printf "%s='%s'\n" NERSC_ACCOUNT "$NERSC_ACCOUNT" NERSC_PROJECT_DIR "$NERSC_PROJECT_DIR" | $SSH "cat > ~/$CODE/site.env"
scp -q -o BatchMode=yes "$IQ/tools/iq_read.py" "$H:$CODE/tools/"
scp -q -o BatchMode=yes "$HERE/iq_nersc.py" "$HERE/iq_nersc_job.slurm" "$H:$CODE/hpc/"

J=$(job)
if [ -z "$J" ]; then
  if [ "${1:-}" != "--submit" ]; then
    echo "no iq-nersc job on NERSC. Submit one (it bills while it runs):  $0 --submit"; exit 1
  fi
  $SSH "cd ~/$CODE/hpc && sbatch -A $NERSC_ACCOUNT iq_nersc_job.slurm"
  J=$(job)
fi
JOBID=${J%% *}
echo "job $J; waiting for RUNNING (shared queue: usually seconds to minutes)"
for _ in $(seq 1 120); do
  STATE=$($SSH "squeue -j $JOBID -h -o %T" 2>/dev/null || true)
  [ "$STATE" = "RUNNING" ] && break
  [ -z "$STATE" ] && { echo "job $JOBID is gone: ssh $H 'cat ~/$CODE/hpc/logs/iq_nersc_$JOBID.out'"; exit 1; }
  sleep 5
done
[ "$STATE" = "RUNNING" ] || { echo "job $JOBID still $STATE after 10 min; re-run this script later"; exit 1; }

for _ in $(seq 1 24); do        # the node file is written by the job itself; a stale one names an older job
  read -r NODE PORT NJOB < <($SSH "cat ~/$CODE/server_node.txt" 2>/dev/null || echo "- - -") || true
  [ "${NJOB:-}" = "$JOBID" ] && break
  sleep 5
done
[ "${NJOB:-}" = "$JOBID" ] || { echo "server_node.txt does not name job $JOBID yet"; exit 1; }
echo "worker: node=$NODE port=$PORT job=$JOBID"

release_port
sleep 1
open_forward "$NODE" "$PORT" || { echo "could not open the forward"; exit 1; }
for _ in $(seq 1 12); do
  if python3 -B "$HERE/iq_nersc.py" ping --host 127.0.0.1 --port "$LOCAL_PORT" 2>/dev/null; then
    echo "NERSC tier READY: the IQ server reaches it at $(cfg NERSC_BACKEND) (REPORT_SITE=$(cfg REPORT_SITE))"
    echo "tear down:  $0 --down"
    exit 0
  fi
  sleep 5
done
echo "tunnel up but the worker does not answer: ssh $H 'tail ~/$CODE/hpc/logs/iq_nersc_$JOBID.out'"
exit 1
