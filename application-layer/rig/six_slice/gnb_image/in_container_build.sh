#!/usr/bin/env bash
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
# in_container_build.sh -- runs INSIDE a container from oai-gnb-slicing:v2.2-pcellfix (Dockerfile RUN
# step, or build_gnb_image.sh's `docker run`). Patches the image's own tree and rebuilds incrementally
# with the image's cached CMake configuration. Never re-runs cmake; never copies the repo tree in.
#
# Every gate is a plain command under `set -e` (no `! cmd`, no `cmd | grep -q` producer pipes, no
# gate as a non-final member of an && list), so a failed check stops the build.
set -euxo pipefail
SIX=${SIX:-/six_slice}
OAI=/root/openairinterface5g
B=$OAI/cmake_targets/ran_build/build
PATCH=$SIX/0002-e1ap-max-pdu-8.patch
JOBS=${JOBS:-8}
fail(){ echo "IN_CONTAINER_BUILD FAIL: $*" >&2; exit 1; }
has(){ grep -Fq -- "$1" "$2" || fail "missing '$1' in $2"; }

cd "$OAI"
# 1. the pcellfix RRC edits must already be in this tree (audited 2026-10-01: they are, byte-identical
#    to the repo working tree), so patch 0001 is NOT applied
has 'fallback to RRC setup: cell %ld not found, rejecting UE' openair2/RRC/NR/rrc_gNB.c
has 'Failed to send Initial UE Message: no serving cell for UE %u, dropping' openair2/RRC/NR/rrc_gNB_NGAP.c
# 2. the base is unpatched
has '#define E1AP_MAX_NUM_PDU_SESSIONS 4' openair2/COMMON/e1ap_messages_types.h
# 3. the build dir is the one the deployed binary came from: ninja, AVX512 off, USRP on
has 'CMAKE_MAKE_PROGRAM:FILEPATH=/usr/bin/ninja' "$B/CMakeCache.txt"
has 'AVX512:BOOL=OFF' "$B/CMakeCache.txt"
has 'OAI_USRP:BOOL=ON' "$B/CMakeCache.txt"
test -x "$B/nr-softmodem"

# 4. patch (dry run first)
patch --dry-run -p1 -N --batch < "$PATCH"
patch -p1 -N --batch < "$PATCH"
has '#define E1AP_MAX_NUM_PDU_SESSIONS 8' openair2/COMMON/e1ap_messages_types.h
has 'but E1AP_MAX_NUM_PDU_SESSIONS is %d' openair2/RRC/NR/rrc_gNB_NGAP.c

# 5. incremental build with the cached configuration. The header is in the ITTI message union, so most
#    of openair2/openair3 recompiles [E: tens of minutes on 8 cores].
cd "$B"
md5sum nr-softmodem > /tmp/nr-softmodem.before.md5
ninja -j"$JOBS" nr-softmodem
# every other CMake target with an object that includes the header (dlopen'd modules included)
ninja -t deps > /tmp/ninja_deps.txt
awk '/^[^ \t]/{o=$1} /e1ap_messages_types\.h/{print o}' /tmp/ninja_deps.txt \
  | sed -n 's#.*CMakeFiles/\([^/]*\)\.dir/.*#\1#p' | sort -u > /tmp/e1ap_targets.txt
# an empty list means ninja kept no deps log, and the module rebuild below would silently do nothing
test -s /tmp/e1ap_targets.txt || fail "ninja -t deps found no target including e1ap_messages_types.h (.ninja_deps missing?)"
cat /tmp/e1ap_targets.txt
while read -r t; do ninja -j"$JOBS" "$t"; done < /tmp/e1ap_targets.txt

# 6. verify: a new binary, carrying the new literal, and nothing left to build
cmp -s /tmp/nr-softmodem.before.md5 <(md5sum nr-softmodem) && fail "nr-softmodem did not change"
strings nr-softmodem > /tmp/strings.txt
has 'but E1AP_MAX_NUM_PDU_SESSIONS is %d' /tmp/strings.txt
has 'fallback to RRC setup: cell %ld not found, rejecting UE' /tmp/strings.txt
ninja -n nr-softmodem > /tmp/ninja_n.txt
# OAI's VCD check and LDPC header generators are custom commands that run on every build, so `ninja -n` never
# says "no work to do" here (also true of the cap8-iq UE build). What must be absent is any pending compile or link.
if grep -Eq 'Building (C|CXX) object|Linking' /tmp/ninja_n.txt; then fail "compile/link steps still pending in /tmp/ninja_n.txt"; fi
mkdir -p /opt/six_slice
cp "$PATCH" /opt/six_slice/
{ echo "six_slice gNB e1ap8 build $(date -u +%FT%TZ)"; echo "base oai-gnb-slicing:v2.2-pcellfix";
  md5sum nr-softmodem; cat /tmp/e1ap_targets.txt; } > /opt/six_slice/BUILD_INFO.txt
rm -f /tmp/strings.txt /tmp/ninja_deps.txt
echo "IN_CONTAINER_BUILD OK"
