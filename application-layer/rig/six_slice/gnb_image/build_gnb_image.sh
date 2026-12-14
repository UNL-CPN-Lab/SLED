#!/usr/bin/env bash
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
# build_gnb_image.sh -- build oai-gnb-slicing:v2.2-pcellfix-e1ap8 on the workstation (PHASE1_PLAN 6.2, D7).
#
#   bash app_layer/rig/six_slice/gnb_image/build_gnb_image.sh            # checks, build, commit (local tag only)
#   CHECK_ONLY=1 bash app_layer/rig/six_slice/gnb_image/build_gnb_image.sh   # run the refusals, build nothing
#
# WRITTEN 2026-10-01, NOT RUN. Run it only when the rig is idle and you have said yes to D7.
#
# How: `docker run --cpuset-cpus` a throwaway container FROM the deployed gNB image, patch + rebuild
# inside it (in_container_build.sh), `docker commit` it to the new tag, remove the container. The compile
# is confined to CPUS so it cannot land on cores the radio stack uses. No registry push, ever: back the
# image up with `docker save`, and count any registry copy only after a `docker pull` proves it.
#
# Refuses when: a campaign/harness script is running; the gnb container is running (unless
# ALLOW_GNB_RUNNING=1); the base image ID is not the audited one; the patch is not the audited one;
# the target tag already exists (unless FORCE=1).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
BASE=oai-gnb-slicing:v2.2-pcellfix
BASE_ID=sha256:70ea0dfd155bd2364c212a76a199d0e2b80ddbe79ca88e67ff18a299b366b451   # audited 2026-10-01
TAG=${TAG:-oai-gnb-slicing:v2.2-pcellfix-e1ap8}
PATCH=$HERE/0002-e1ap-max-pdu-8.patch
PATCH_MD5=${PATCH_MD5:-24e61ec034a31d31005c252bb36733c7}   # the audited 0002; override only after re-auditing
NCPU=$(nproc)
CPUS=${CPUS:-$((NCPU-8))-$((NCPU-1))}  # the last 8 logical CPUs
JOBS=${JOBS:-8}
NAME=six_slice_gnb_e1ap8_build
die(){ echo "build_gnb_image: REFUSING: $*" >&2; exit 3; }

# 1. never alongside the live campaign or the harness
RUNNING=$(pgrep -af 'ratio_sweep|exp1_campaign|exp1_keepalive|ul_pass\.sh|dl_pass\.sh|set_ratio_and_attach|capacity_ul|sensor_scaling_campaign|ratio_campaign|modeb_pass|mcs_watchdog' \
          | grep -v -e "$$" -e pgrep || true)
[ -z "$RUNNING" ] || die "campaign/harness processes are running:
$RUNNING"
if [ "$(docker inspect -f '{{.State.Running}}' gnb 2>/dev/null || echo false)" = true ] && [ "${ALLOW_GNB_RUNNING:-0}" != 1 ]; then
  die "the gnb container is running (an OTA cell is up). Build when the rig is idle, or set ALLOW_GNB_RUNNING=1"
fi
# 2. the inputs are the audited ones
GOT=$(docker image inspect -f '{{.Id}}' "$BASE" 2>/dev/null || true)
[ "$GOT" = "$BASE_ID" ] || die "$BASE is $GOT, audited $BASE_ID: re-run the audit (E1AP_AUDIT.md) first"
[ -f "$PATCH" ] || die "missing $PATCH"
[ -f "$HERE/in_container_build.sh" ] || die "missing in_container_build.sh"
if [ -n "$PATCH_MD5" ]; then
  [ "$(md5sum < "$PATCH" | cut -c1-32)" = "$PATCH_MD5" ] || die "patch md5 differs from PATCH_MD5"
fi
if docker image inspect "$TAG" >/dev/null 2>&1 && [ "${FORCE:-0}" != 1 ]; then
  die "$TAG already exists (FORCE=1 to replace the tag; the old image stays under its ID)"
fi
docker ps -a --format '{{.Names}}' | grep -qx "$NAME" && die "a container named $NAME exists; inspect and remove it first"
echo "build_gnb_image: checks passed. base $BASE ($BASE_ID), patch $(md5sum < "$PATCH" | cut -c1-12), cpus $CPUS, jobs $JOBS"
[ "${CHECK_ONLY:-0}" = 1 ] && { echo "CHECK_ONLY=1: stopping before the build"; exit 0; }

# 3. build in a throwaway container, CPU-confined, no network, low share
docker run --name "$NAME" --cpuset-cpus "$CPUS" --cpu-shares 128 --network none \
  -e SIX=/six_slice -e JOBS="$JOBS" -v "$HERE:/six_slice:ro" \
  "$BASE" bash /six_slice/in_container_build.sh 2>&1 | tee "$HERE/build_$(date +%Y%m%d-%H%M%S).log" || true
[ "$(docker inspect -f '{{.State.ExitCode}}' "$NAME")" = 0 ] || { echo "build failed; container $NAME kept for inspection"; exit 1; }

# 4. commit (restore the base image's CMD/WORKDIR; the bind mount is not part of the image)
docker commit \
  --change 'CMD ["/bin/bash"]' --change 'WORKDIR /root' \
  -m "six_slice 0002: E1AP_MAX_NUM_PDU_SESSIONS 4->8 + trigger_bearer_setup bound check, FROM $BASE ($BASE_ID)" \
  "$NAME" "$TAG"
docker rm "$NAME" >/dev/null
NEW=$(docker image inspect -f '{{.Id}}' "$TAG")
echo "build_gnb_image: $TAG = $NEW"
cat <<EOF
Next (by hand, in this order):
  1. rfsim smoke test with 5-6 PDU sessions on $TAG (and a re-establishment if one can be provoked).
  2. Ledger: log/BUILDS.md gets v2.2-pcellfix (missing today) and this tag, with $NEW.
  3. Backup: docker save $TAG | gzip > <image-backups>/oai-gnb-slicing_v2.2-pcellfix-e1ap8.tar.gz
  4. Only then: s5_iq_cl.diff sets GNB_IMAGE=$TAG in configs/config4-n46-5500/.env.
  No registry push from this script.
EOF
