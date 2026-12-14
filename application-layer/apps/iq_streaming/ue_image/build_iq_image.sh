#!/usr/bin/env bash
# build_iq_image.sh - IDLE-WINDOW builder for oai-nr-ue-slicing:v2.1-tdm-cap8-iq (IQSNAP_SPEC_v1.0 rev 3).
#
#   cd app_layer/apps/iq_streaming/ue_image && ./build_iq_image.sh
#
# What it does (one command, logs everything to $LOG_DIR/build_iq_image_<timestamp>.log):
#   0. refuses to start while a campaign script runs (pgrep -f "exp1_campaign.sh|ul_pass.sh|dl_pass.sh|capacity_ul.sh");
#      keeps polling and ABORTS (docker kill of its own build container, by ID) if one appears mid-build or mid-save
#   1. checks the base: exact cap8 tag (not -b2xxfix), RootFS layer-list sha256 prefix 9563dd3e, disk space
#   2. build: `docker create` from cap8 with --cpuset-cpus ${BUILD_CPUS:-0-7} --cpus=8 (CPU-confined; no buildx),
#      docker cp the patch + build_iq.sh + iq_gates.sh to /tmp (as the Dockerfile's COPY), start; inside:
#      nice -n 10 bash /tmp/build_iq.sh = base pins/markers, patch dry run, patch -p1 -N --batch,
#      ./build_oai -w USRP --ninja --nrUE --noavx512 --build-tool-opt -j8, cp to /opt, every gate of spec 15
#   3. docker commit -> oai-nr-ue-slicing:v2.1-tdm-cap8-iq (ENV IQSNAP_IMAGE, CMD/WORKDIR restored, labels: source, patch md5, ...)
#   4. smoke tests in throwaway containers (--rm --network none --cpus=1): nr-uesoftmodem --help; strings (NAS_SEC_DBG +
#      the iqsnap literals); rt_selftest + rt_audit on nr-ue-iqsnap.c.o; ldd; RUNPATH; /iqsnap absent; so.sha256
#   5. docker save -> $BACKUP_DIR/oai-nr-ue-slicing_v2.1-tdm-cap8-iq.tar (+ .md5). NO registry push.
#
# Environment knobs:
#   BUILD_CPUS (0-7)          cpuset of the build container (it also gets --cpus=8)
#   IQ_BUILD_IGNORE_PIDS ("") space-separated PIDs to ignore in the campaign check (e.g. a watcher loop whose command
#                             line merely CONTAINS the script names; the check prints every match so you can decide)
#   IQ_BUILD_TIMEOUT (5400)   seconds before the build container is killed
#   IQ_FORCE (0)              1 = an existing ...-cap8-iq tag is re-tagged ...-cap8-iq-prev-<ts> and rebuilt
#   IQ_SKIP_SAVE (0)          1 = skip docker save
#   LOG_DIR ($BACKUP_DIR/build_logs)
# Option: --dry-run   run steps 0-1 only (campaign guard, base/layer/input/space checks) and exit; creates nothing
set -euo pipefail
DRY=0; if [ "${1:-}" = --dry-run ]; then DRY=1; fi
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../../../.." && pwd)
BASE=<registry>/oai-nr-ue-slicing:v2.1-tdm-cap8
BASE_LAYERS_PREFIX=9563dd3e
TAG=oai-nr-ue-slicing:v2.1-tdm-cap8-iq
BACKUP_DIR=<image-backups>
TAR=$BACKUP_DIR/oai-nr-ue-slicing_v2.1-tdm-cap8-iq.tar
BUILD_CPUS=${BUILD_CPUS:-0-7}
IQ_BUILD_TIMEOUT=${IQ_BUILD_TIMEOUT:-5400}
LOG_DIR=${LOG_DIR:-$BACKUP_DIR/build_logs}
TS=$(date +%Y%m%d_%H%M%S)
PATCH=$HERE/patches/0001-iqsnap-ring.patch
GUARD_RE='exp1_campaign.sh|ul_pass.sh|dl_pass.sh|capacity_ul.sh'
OBJ=/root/openairinterface5g/cmake_targets/ran_build/build/CMakeFiles/nr-uesoftmodem.dir/executables/nr-ue-iqsnap.c.o
BIN=/opt/oai-nr-ue/bin/nr-uesoftmodem
mkdir -p "$LOG_DIR"
LOG=$LOG_DIR/build_iq_image_$TS.log
exec > >(tee -a "$LOG") 2>&1
CID=""; BGPID=""
say()  { echo "[$(date +%H:%M:%S)] $*"; }
fail() { say "BUILD_IQ_IMAGE FAIL: $*"; exit 1; }
cleanup() {
  if [ -n "$BGPID" ]; then kill "$BGPID" 2>/dev/null || true; fi
  if [ -n "$CID" ]; then say "build container kept for forensics: $CID  (remove with: docker rm $CID)"; fi
}
trap cleanup EXIT
say "log: $LOG"

# ---- 0. campaign guard ----
ancestors() { local p=$$; while [ -n "$p" ] && [ "$p" -gt 1 ]; do echo "$p"; p=$(ps -o ppid= -p "$p" | tr -d ' '); done; }
SELF=" $(ancestors | tr '\n' ' ') ${IQ_BUILD_IGNORE_PIDS:-} "
campaign_pids() {   # literal check from the plan; minus this script's own ancestry and explicitly ignored PIDs
  local p
  for p in $(pgrep -f "$GUARD_RE" || true); do
    case "$SELF" in *" $p "*) ;; *) if [ -e "/proc/$p" ]; then echo "$p"; fi ;; esac
  done
}
report_campaign() {
  local p
  for p in "$@"; do
    say "  campaign match pid $p: $(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | cut -c1-200)"
    if tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -q 'pgrep'; then
      say "    ^ this looks like a WATCHER loop (its command line contains pgrep), not a campaign. If so, re-run with"
      say "      IQ_BUILD_IGNORE_PIDS=\"$p\" ./build_iq_image.sh"
    fi
  done
}
# mid-build / mid-save: a match whose command line contains 'pgrep' is a watcher loop, not a campaign (the campaign
# scripts always run as their own 'bash .../exp1_campaign.sh' etc. processes, which are still caught). Log it once.
WATCHERS_SEEN=" "
scan_running_campaign() {   # sets global P (no subshell, so WATCHERS_SEEN persists and each watcher is logged once)
  local p cl
  P=""
  for p in $(campaign_pids); do
    cl=$( { tr '\0' ' ' < "/proc/$p/cmdline"; } 2>/dev/null || true)
    case "$cl" in
      "") ;;                                   # exited between pgrep and the read: nothing to guard against
      *pgrep*) case "$WATCHERS_SEEN" in *" $p "*) ;; *) WATCHERS_SEEN="$WATCHERS_SEEN$p "; say "  (watcher pid $p ignored mid-build: $(echo "$cl" | cut -c1-120))" ;; esac ;;
      *) P="$P $p" ;;
    esac
  done
  P=${P# }
}
P=$(campaign_pids)
if [ -n "$P" ]; then
  say "REFUSING TO START: a campaign script appears to be running (pattern: $GUARD_RE)"
  # shellcheck disable=SC2086
  report_campaign $P
  exit 2
fi
say "campaign guard: clear (ignored: ${IQ_BUILD_IGNORE_PIDS:-none})"
say "running containers (informational): $(docker ps --format '{{.Names}}' | tr '\n' ' ')"

# ---- 1. base, inputs, space ----
for f in "$PATCH" "$HERE/build_iq.sh" "$HERE/iq_gates.sh"; do test -s "$f" || fail "missing $f"; done
BASE_ID=$(docker image inspect "$BASE" --format '{{.Id}}' 2>/dev/null) || fail "base image $BASE not loaded (docker load -i $BACKUP_DIR/oai-nr-ue-slicing_v2.1-tdm-cap8.tar)"
case "$BASE" in *b2xxfix*) fail "base must be plain cap8";; esac
BASE_LAYERS=$(docker image inspect "$BASE_ID" --format '{{json .RootFS.Layers}}' | sha256sum | cut -d' ' -f1)
case "$BASE_LAYERS" in "$BASE_LAYERS_PREFIX"*) ;; *) fail "base layer-list sha256 $BASE_LAYERS does not start with $BASE_LAYERS_PREFIX";; esac
say "base $BASE = $BASE_ID (layers sha256 $BASE_LAYERS)"
if docker image inspect "$TAG" > /dev/null 2>&1; then
  if [ "${IQ_FORCE:-0}" = 1 ]; then
    docker tag "$TAG" "$TAG-prev-$TS"; say "existing $TAG re-tagged $TAG-prev-$TS"
  else
    fail "$TAG already exists (IQ_FORCE=1 re-tags it as -prev-<ts> and rebuilds)"
  fi
fi
PATCH_MD5=$(md5sum < "$PATCH" | cut -c1-32)
PATCH_SHA256=$(sha256sum < "$PATCH" | cut -c1-64)                                 # smoke test: BUILDINFO must name this patch
BUILD_MD5=$(md5sum < "$HERE/build_iq.sh" | cut -c1-32)
GATES_MD5=$(md5sum < "$HERE/iq_gates.sh" | cut -c1-32)
GIT_HEAD=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)     # read-only
say "patch md5 $PATCH_MD5  build_iq.sh md5 $BUILD_MD5  iq_gates.sh md5 $GATES_MD5  repo HEAD $GIT_HEAD"
ROOT=$(docker info --format '{{.DockerRootDir}}')
avail_gb() { df -P -BG "$1" | awk 'NR==2 {sub("G","",$4); print $4}'; }
if [ "$(avail_gb "$ROOT")" -lt 20 ]; then fail "less than 20 GB free under $ROOT"; fi
if [ "${IQ_SKIP_SAVE:-0}" != 1 ] && [ "$(avail_gb "$BACKUP_DIR")" -lt 20 ]; then fail "less than 20 GB free in $BACKUP_DIR for the tar (~6.5 GB expected; the cap8 tar is 6.36 GB)"; fi
say "space: $(avail_gb "$ROOT") GB free under $ROOT, $(avail_gb "$BACKUP_DIR") GB in $BACKUP_DIR"
if [ "$DRY" = 1 ]; then say "--dry-run: steps 0-1 passed; nothing built"; exit 0; fi

# ---- 2. build in a CPU-confined container ----
T0=$(date +%s)
# the base has Entrypoint null and Cmd ["/bin/bash"]: keep the null entrypoint, override only Cmd (restored at commit)
CID=$(docker create --name "iqbuild-$TS" --cpuset-cpus="$BUILD_CPUS" --cpus=8 "$BASE" \
        /bin/bash -c 'exec nice -n 10 bash /tmp/build_iq.sh')
say "build container $CID (cpuset $BUILD_CPUS, --cpus=8, nice 10 inside)"
docker cp "$PATCH" "$CID:/tmp/0001-iqsnap-ring.patch"
docker cp "$HERE/build_iq.sh" "$CID:/tmp/build_iq.sh"
docker cp "$HERE/iq_gates.sh" "$CID:/tmp/iq_gates.sh"
docker start "$CID" > /dev/null
docker logs -f "$CID" &
BGPID=$!
while [ "$(docker inspect -f '{{.State.Running}}' "$CID")" = true ]; do
  sleep 10
  scan_running_campaign
  if [ -n "$P" ]; then
    say "ABORT: a campaign script started during the build"
    # shellcheck disable=SC2086
    report_campaign $P
    docker kill "$CID" > /dev/null || true
    fail "build aborted (campaign); container $CID kept"
  fi
  if [ $(( $(date +%s) - T0 )) -gt "$IQ_BUILD_TIMEOUT" ]; then
    docker kill "$CID" > /dev/null || true
    fail "build exceeded IQ_BUILD_TIMEOUT=${IQ_BUILD_TIMEOUT}s"
  fi
done
wait "$BGPID" 2>/dev/null || true; BGPID=""
RC=$(docker inspect -f '{{.State.ExitCode}}' "$CID")
say "build container exited rc=$RC after $(( $(date +%s) - T0 )) s"
if [ "$RC" != 0 ]; then fail "build_iq.sh failed (rc $RC); see the log above"; fi
docker logs "$CID" 2>&1 | tail -n 5 > "$LOG_DIR/.tail.$TS"
grep -q 'BUILD_IQ OK' "$LOG_DIR/.tail.$TS" || fail "build_iq.sh did not print BUILD_IQ OK"
rm -f "$LOG_DIR/.tail.$TS"

# ---- 3. commit ----
NEW_ID=$(docker commit \
  --change 'CMD ["/bin/bash"]' --change 'WORKDIR /root' \
  --change 'ENV IQSNAP_IMAGE=oai-nr-ue-slicing:v2.1-tdm-cap8-iq' \
  --change "LABEL org.unl.iqsnap.source=\"oai-slicing app_layer/apps/iq_streaming/ue_image (repo HEAD $GIT_HEAD + uncommitted ue_image), IQSNAP_SPEC_v1.0 rev 3\"" \
  --change "LABEL org.unl.iqsnap.patch=\"0001-iqsnap-ring.patch\" org.unl.iqsnap.patch_md5=\"$PATCH_MD5\"" \
  --change "LABEL org.unl.iqsnap.build_iq_md5=\"$BUILD_MD5\" org.unl.iqsnap.iq_gates_md5=\"$GATES_MD5\"" \
  --change "LABEL org.unl.iqsnap.base=\"$BASE\" org.unl.iqsnap.base_id=\"$BASE_ID\" org.unl.iqsnap.base_layers_sha256=\"$BASE_LAYERS\"" \
  --change "LABEL org.unl.iqsnap.built_by=\"build_iq_image.sh\" org.unl.iqsnap.built_at=\"$TS\" org.unl.iqsnap.build_cpus=\"$BUILD_CPUS\"" \
  -m "iqsnap v1.0: 0001-iqsnap-ring.patch (md5 $PATCH_MD5) on cap8; build_iq.sh" \
  "$CID" "$TAG")
say "committed $TAG = $NEW_ID"
docker rm "$CID" > /dev/null; CID=""
# the new image must be the cap8 layers plus exactly one layer, with the env and config restored
BASE_N=$(docker image inspect "$BASE_ID" --format '{{len .RootFS.Layers}}')
NEW_N=$(docker image inspect "$TAG" --format '{{len .RootFS.Layers}}')
NEW_PREFIX=$(docker image inspect "$TAG" --format '{{json .RootFS.Layers}}' | python3 -c "import json,sys; print(json.dumps(json.load(sys.stdin)[:$BASE_N], separators=(',', ':')))" | sha256sum | cut -d' ' -f1)
BASE_JSON=$(docker image inspect "$BASE_ID" --format '{{json .RootFS.Layers}}' | python3 -c "import json,sys; print(json.dumps(json.load(sys.stdin), separators=(',', ':')))" | sha256sum | cut -d' ' -f1)
if [ "$NEW_PREFIX" != "$BASE_JSON" ] || [ "$NEW_N" != $((BASE_N + 1)) ]; then fail "layer stack is not cap8 + 1 layer ($BASE_N -> $NEW_N)"; fi
docker image inspect "$TAG" --format '{{json .Config.Env}}' | grep -q 'IQSNAP_IMAGE=oai-nr-ue-slicing:v2.1-tdm-cap8-iq' || fail "IQSNAP_IMAGE env missing"
docker image inspect "$TAG" --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}} {{.Config.WorkingDir}}' > "$LOG_DIR/.cfg.$TS"
grep -qx 'null \["/bin/bash"\] /root' "$LOG_DIR/.cfg.$TS" || fail "config not restored: $(cat "$LOG_DIR/.cfg.$TS") (want null [\"/bin/bash\"] /root)"
rm -f "$LOG_DIR/.cfg.$TS"
say "layers: cap8 ($BASE_N) + 1; new layer size $(docker history --format '{{.Size}}' "$TAG" | sed -n 1p)"

# ---- 4. smoke tests (throwaway containers, no network, 1 CPU, no radio) ----
SMOKE=(docker run --rm --network none --cpus=1 --entrypoint /bin/bash)
say "smoke: nr-uesoftmodem --help"
"${SMOKE[@]}" "$TAG" -c "cd /tmp && timeout 30 $BIN --help > /tmp/h 2>&1; rc=\$?; grep -q 'Help for section (root section)' /tmp/h || { tail -5 /tmp/h; exit 9; }; exit \$rc" \
  || fail "nr-uesoftmodem --help failed"
say "smoke: strings, ldd, RUNPATH, files, /iqsnap absent, liboai_usrpdevif.so vs so.sha256"
"${SMOKE[@]}" "$TAG" -c "set -euo pipefail
  B=/root/openairinterface5g/cmake_targets/ran_build/build
  grep -Faq NAS_SEC_DBG $BIN
  grep -Faq 'OAIQSNAP-1.0-SRC' $BIN
  grep -Faq 'iqsnap: disabled (iqsnap.enable=0)' $BIN
  grep -Faq 'iqsnap: ENABLED path=' $BIN
  cmp $BIN \$B/nr-uesoftmodem
  readelf -d $BIN > /tmp/d; grep -Eq \"(RUNPATH|RPATH).*\\[\$B\\]\" /tmp/d
  ldd $BIN > /tmp/l; if grep -q 'not found' /tmp/l; then cat /tmp/l; exit 3; fi
  test ! -e /iqsnap
  test -s /opt/oai-nr-ue/iqsnap/BUILDINFO; test -s /opt/oai-nr-ue/iqsnap/so.sha256; test -s /opt/oai-nr-ue/iqsnap/toolchain.txt
  (cd \$B && sha256sum -c --quiet /opt/oai-nr-ue/iqsnap/so.sha256)
  test \"\$IQSNAP_IMAGE\" = oai-nr-ue-slicing:v2.1-tdm-cap8-iq
  nm $BIN > /tmp/n; grep -q ' T iqsnap_on_slot\$' /tmp/n; grep -q ' T iqsnap_init\$' /tmp/n
  grep -q '^$PATCH_SHA256  /tmp/0001-iqsnap-ring.patch\$' /opt/oai-nr-ue/iqsnap/BUILDINFO
  echo SMOKE_STRINGS_OK" || fail "strings/ldd/files smoke test"
say "smoke: rt_selftest + rt_audit on nr-ue-iqsnap.c.o (image toolchain)"
"${SMOKE[@]}" -v "$HERE:/iq:ro" "$TAG" -c "set -euo pipefail; T=/tmp/iqb; BIN=$BIN; mkdir -p \$T; . /iq/iq_gates.sh
  test -s $OBJ || fail 'missing object'
  rt_selftest
  rt_audit $OBJ iqsnap_on_slot || fail 'RT audit (T0.2)'
  grep -Eqx 'memcpy|__memcpy_chk' \$T/rt.iqsnap_on_slot.s.tgt || fail 'no memcpy relocation'
  echo \"relocated branch targets: \$(tr '\n' ' ' < \$T/rt.iqsnap_on_slot.s.tgt)\"
  echo RT_AUDIT_OK" || fail "RT audit smoke test"

# ---- 5. docker save (no push) ----
if [ "${IQ_SKIP_SAVE:-0}" = 1 ]; then
  say "IQ_SKIP_SAVE=1: docker save skipped"
else
  if [ -e "$TAR" ]; then mv "$TAR" "$TAR.prev-$TS"; say "previous tar moved to $TAR.prev-$TS"; fi
  say "docker save $TAG -> $TAR"
  nice -n 10 ionice -c3 docker save -o "$TAR.partial" "$TAG" &
  BGPID=$!
  while kill -0 "$BGPID" 2>/dev/null; do
    sleep 10
    scan_running_campaign
    if [ -n "$P" ]; then
      # shellcheck disable=SC2086
      report_campaign $P
      kill "$BGPID" 2>/dev/null || true; wait "$BGPID" 2>/dev/null || true; BGPID=""
      rm -f "$TAR.partial"
      fail "docker save aborted (campaign started); the image $TAG is committed, re-run the save later with: docker save -o $TAR $TAG"
    fi
  done
  if wait "$BGPID"; then BGPID=""; else BGPID=""; rm -f "$TAR.partial"; fail "docker save failed"; fi
  mv "$TAR.partial" "$TAR"
  MD5=$(nice -n 10 ionice -c3 md5sum < "$TAR" | cut -c1-32)
  echo "$MD5  $(basename "$TAR")" > "$TAR.md5"
  say "saved $(du -h "$TAR" | cut -f1)  md5 $MD5  ($TAR.md5)"
fi
say "DONE in $(( $(date +%s) - T0 )) s: $TAG = $NEW_ID ; patch md5 $PATCH_MD5 ; no registry push (count a push only after a docker pull succeeds)"
