#!/usr/bin/env bash
# build_iq.sh - runs INSIDE the cap8 image (Dockerfile.nrue-iq RUN, or build_iq_image.sh's build container).
# IQSNAP_SPEC_v1.0 rev 3 section 15, verbatim except:
#   - the gate functions live in iq_gates.sh (sourced; byte-identical to the spec text) so the smoke test can reuse them;
#   - OBJ path is now verified against the cap8 build.ninja ([V], was [E]);
#   - BUILDINFO also hashes iq_gates.sh.
# Expects /tmp/0001-iqsnap-ring.patch, /tmp/build_iq.sh, /tmp/iq_gates.sh. Never run on the host.
set -euxo pipefail
OAI=/root/openairinterface5g; B=$OAI/cmake_targets/ran_build/build; BIN=/opt/oai-nr-ue/bin/nr-uesoftmodem
OBJ=$B/CMakeFiles/nr-uesoftmodem.dir/executables/nr-ue-iqsnap.c.o      # [V] build.ninja: CMakeFiles/nr-uesoftmodem.dir/executables/nr-ue.c.o
INFO=/opt/oai-nr-ue/iqsnap; T=/tmp/iqb
mkdir -p "$INFO" "$T"
# shellcheck source=iq_gates.sh
. "${IQ_GATES:-/tmp/iq_gates.sh}"                    # fail has hasnt binhas isa_scan rt_audit rt_selftest (spec 15, verbatim)
cd "$OAI"
{ gcc --version; objdump --version; ld --version; } > "$INFO/toolchain.txt"      # image toolchain, recorded (F32)
# 1. base identity: pre-patch pins (git HEAD content; nr-ue-ru.c/usrp_lib.cpp pin the stock short-read path, F29)
sha256sum -c - <<'SUMS'
1a8d4d3193fb0b40b764b92373ddf6a9680d2fc2004d49ae30d06e6bfb44b373  executables/nr-ue.c
face72a94330cd8f9a2e413c3a8d47735c0acbbe0ca02fd59b805ea56e4afae4  executables/nr-uesoftmodem.c
0e1439a90b41f69224d8570796e1528139f37ba286adf6b7b6264036172afc17  CMakeLists.txt
e102bddb5e32c59a978b39d1d7ed867a76be8bbbfbec71b379a77bc7517ab178  executables/nr-ue-ru.c
845a457d7305ac0316194f5f6523276bed3478c60abe5b983164f844eb8a21ae  radio/USRP/usrp_lib.cpp
adb1ab02c7149976f6a46f20682dba8ead6860eff0932ccab5a7a89d7a2b2415  openair1/PHY/NR_REFSIG/sss_nr.h
200621f5db319acc6ddc39180995476134c622aaa9764c8b9e9e20f08b2382b3  openair1/PHY/NR_UE_TRANSPORT/sss_nr.c
f45a892c9542fe01dbae323fc62274b3c2368fcfabcef806b394cf7646b7524f  openair1/PHY/NR_UE_TRANSPORT/nr_prach.c
SUMS
for f in nr-ue-iqsnap.c nr-ue-iqsnap.h iqsnap_abi.h iqsnap_ring.h iqsnap_ring.c; do
  test ! -e "executables/$f" || fail "executables/$f already exists"
done
# 2. lineage markers: reject b2xxfix (F30), nasfix, stock and ul-proto (F29) bases
has NAS_SEC_DBG openair3/NAS/NR_UE/nr_nas_msg.c
grep -q 'ul_slice_lcids\[8\]' openair2/LAYER2/NR_MAC_UE/mac_defs.h || fail "mac_defs.h is not cap8"
grep -q 'ul_slice_count < 8' openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c || fail "nr_ue_procedures.c is not cap8"
has 'define SSS_METRIC_FLOOR_NR   (30000)' openair1/PHY/NR_REFSIG/sss_nr.h
has 'define SSS_METRIC_FLOOR_NR   (30000)' openair1/PHY/NR_UE_TRANSPORT/sss_nr.c
has 'const int16_t amp = prach_pdu->prach_tx_power;' openair1/PHY/NR_UE_TRANSPORT/nr_prach.c
hasnt 'dBm was used as amplitude' openair1/PHY/NR_UE_TRANSPORT/nr_prach.c
hasnt 'Tolerate short reads' executables/nr-ue-ru.c
hasnt 'ret = nsamps' executables/nr-ue-ru.c
cmp "$BIN" "$B/nr-uesoftmodem"
# 3. reproduce the cached configuration
grep -qx 'AVX512:BOOL=OFF' "$B/CMakeCache.txt" || fail "AVX512 cache"
grep -qx 'CMAKE_GENERATOR:INTERNAL=Ninja' "$B/CMakeCache.txt" || fail "generator cache"
# 4. baselines, plus a dry run of the gates against the unpatched cap8 binary (T0.6), before the 10-minute build
(cd "$B" && find . -name '*.so' -type f -exec sha256sum {} + | sort -k2) > "$T/so.before"
isa_scan "$BIN"
binhas NAS_SEC_DBG                                                         # positive control
if grep -Faq 'OAIQSNAP-1.0-SRC' "$BIN"; then fail "cap8 binary already carries iqsnap"; fi   # negative control
rt_selftest
# 5. patch (authoritative dry run is here, in the image tree)
patch --dry-run -p1 < /tmp/0001-iqsnap-ring.patch
patch -p1 -N --batch < /tmp/0001-iqsnap-ring.patch
# 6. build: exactly the original line; no -c/-C/--cmake-opt; one command per line (no '&&' gates);
#    build_oai prints compiler output on the console (F21), and tee keeps it; pipefail keeps the exit code
cd "$OAI/cmake_targets"
./build_oai -w USRP --ninja --nrUE --noavx512 --build-tool-opt -j8 2>&1 | tee "$T/build.log"
cd "$OAI"
# 7. post-build
(cd "$B" && find . -name '*.so' -type f -exec sha256sum {} + | sort -k2) > "$T/so.after"
diff "$T/so.before" "$T/so.after" || fail "a shared object changed; only nr-uesoftmodem may change"
cp "$T/so.before" "$INFO/so.sha256"                 # includes liboai_usrpdevif.so (not rebuilt; loaded via RUNPATH)
cp "$B/nr-uesoftmodem" "$BIN"
cmp "$BIN" "$B/nr-uesoftmodem"
readelf -d "$BIN" > "$T/dyn.txt"
grep -Eq "(RUNPATH|RPATH).*\[$B\]" "$T/dyn.txt" || fail "RUNPATH must keep the build dir"
binhas NAS_SEC_DBG
binhas 'iqsnap: disabled (iqsnap.enable=0)'
binhas 'OAIQSNAP-1.0-SRC'
nm "$BIN" > "$T/nm.txt"
grep -q ' T iqsnap_on_slot$' "$T/nm.txt" || fail "iqsnap_on_slot not exported"
isa_scan "$BIN"                                                            # ISA guard (-march=native)
grep -q 'nr-ue-iqsnap.c' "$T/build.log" || fail "build log does not show nr-ue-iqsnap.c"
if grep -En '(nr-ue-iqsnap|iqsnap_ring|iqsnap_abi)\.[ch]:[0-9]+:[0-9]+: warning:' "$T/build.log"; then fail "iqsnap warnings (T0.4)"; fi
# 8. RT audit (T0.2) on the relocatable object: works with any binutils (F32, F39)
test -s "$OBJ" || fail "missing $OBJ"
rt_audit "$OBJ" iqsnap_on_slot || fail "RT audit (T0.2)"
grep -Eqx 'memcpy|__memcpy_chk' "$T/rt.iqsnap_on_slot.s.tgt" || fail "iqsnap_on_slot does not call memcpy through a relocation"
cp "$T/build.log" "$INFO/build.log"                 # kept for the record (small); the spec deletes $T below
sha256sum /tmp/0001-iqsnap-ring.patch /tmp/build_iq.sh /tmp/iq_gates.sh "$BIN" > "$INFO/BUILDINFO"
rm -rf "$T"
echo "BUILD_IQ OK"
