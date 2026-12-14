#!/usr/bin/env bash
# nersc_probe.sh — collect everything needed to decide whether NERSC can host the
# third inference tier. Read-only: submits nothing, changes nothing.
#
# PREREQ (interactive, user-only): NERSC requires MFA, so a certificate must be
# minted first and it lasts ~24 h:
#     curl -O https://sshproxy.nersc.gov/sshproxy.sh && chmod +x sshproxy.sh
#     ./sshproxy.sh -u <nersc_user>
# After that this script runs unattended until the cert expires.
#
# Usage: ./nersc_probe.sh <nersc_user>
set -u
U=${1:?usage: nersc_probe.sh <nersc_user>}
KEY=${NERSC_KEY:-$HOME/.ssh/nersc}
H=${NERSC_HOST:-perlmutter.nersc.gov}
[ -f "$KEY" ] || { echo "no cert at $KEY — run sshproxy.sh first (see header)"; exit 1; }
S="ssh -i $KEY -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 -o BatchMode=yes $U@$H"

echo "════════ identity / allocation ════════"
$S 'echo "  user   : $USER"
    echo "  host   : $(hostname)"
    echo "  scratch: $SCRATCH"
    echo "  home q : $(myquota 2>/dev/null | head -3 | tail -2)"
    echo "  --- accounts I can charge (this decides whether GPU jobs are possible) ---"
    sacctmgr -nP show assoc user=$USER format=account,partition,qos 2>/dev/null | sort -u | head -10
    echo "  --- iris allocation ---"
    iris -c "select" 2>/dev/null | head -8 || echo "  (iris CLI not available; check iris.nersc.gov)"' 2>&1 | grep -v "^Warning"

echo
echo "════════ GPU partition state and queue depth ════════"
$S 'echo "  --- partitions ---"
    sinfo -o "%20P %5a %12l %6D %10t" 2>/dev/null | head -8
    echo "  --- my jobs ---"
    squeue -u $USER 2>/dev/null | head -5
    echo "  --- how long is the GPU queue? (pending count by qos) ---"
    squeue -p gpu -h -t PD -o "%q" 2>/dev/null | sort | uniq -c | sort -rn | head -5
    echo "  --- QOS available to me (short-turnaround matters for 120 s runs) ---"
    sacctmgr -nP show assoc user=$USER format=qos 2>/dev/null | tr "," "\n" | sort -u | head -12' 2>&1 | grep -v "^Warning"

echo
echo "════════ software for the inference server ════════"
$S 'echo "  python : $(python3 -V 2>&1)"
    echo "  --- pytorch / cuda modules ---"
    module -t avail 2>&1 | grep -iE "^(pytorch|cudatoolkit|cuda|tensorflow)" | head -8
    echo "  --- is a container runtime available (podman/shifter)? ---"
    for c in podman-hpc shifter singularity apptainer; do command -v $c >/dev/null && echo "    $c ✓"; done
    echo "  --- GPU node type ---"
    sinfo -p gpu -o "%20P %10G %30f" 2>/dev/null | head -4' 2>&1 | grep -v "^Warning"

echo
echo "════════ network path (matters more than the GPU here) ════════"
echo "  workstation -> perlmutter login:"
ping -c 5 -W 2 "$H" 2>/dev/null | tail -2 | sed 's/^/    /'
echo "  NOTE: compute nodes are not externally reachable; traffic must tunnel through"
echo "        the login node, so the measured RTT above is the floor for this tier."

echo
echo "════════ policy check you must do by hand ════════"
cat <<'EOF'
  Confirm with NERSC that a long-lived listening service on a compute node,
  reached via an SSH tunnel through the login node, is acceptable use. This is the
  same pattern as their documented Jupyter/port-forwarding workflow, so it is
  likely fine -- but the inference endpoint stays up for the duration of a RAN
  measurement session, which is longer than a typical interactive job.
EOF
