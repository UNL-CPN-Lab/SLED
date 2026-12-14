#!/usr/bin/env bash
# image_compile_check.sh - runs INSIDE a throwaway cap8 container (preflight.sh --image-compile):
#   docker run --rm --cpus=1 --network none -v <ue_image>:/iq:ro --entrypoint /bin/bash <cap8> /iq/test/image_compile_check.sh
# Early T0.4 / T0.2 / T0.6 with the IMAGE toolchain (GCC 13.3) and the real OAI headers, without building anything:
#   - patch the in-image tree (container layer only; discarded with --rm);
#   - compile nr-ue-iqsnap.c and iqsnap_ring.c to objects with the exact nr-uesoftmodem flags from build.ninja;
#   - -fsyntax-only nr-ue.c and nr-uesoftmodem.c before and after the patch (warning counts must not change);
#   - rt_selftest, then rt_audit on nr-ue-iqsnap.c.o (the same functions build_iq.sh uses).
# Sequential gcc, one file at a time, nice 10. Writes only /tmp inside the container.
set -euo pipefail
OAI=/root/openairinterface5g; B=$OAI/cmake_targets/ran_build/build; T=/tmp/iqb; BIN=/opt/oai-nr-ue/bin/nr-uesoftmodem
mkdir -p "$T"
. /iq/iq_gates.sh
cd "$OAI"
echo "== toolchain: $(gcc --version | head -1); $(objdump --version | head -1)"
# exact compile variables of the nr-uesoftmodem target (taken from the nr-ue.c.o edge of build.ninja)
L=$(grep -n '^build CMakeFiles/nr-uesoftmodem.dir/executables/nr-ue.c.o:' "$B/build.ninja" | head -1 | cut -d: -f1)
test -n "$L" || fail "nr-ue.c.o edge not found in build.ninja"
awk -v l="$L" 'NR > l { if ($0 == "") exit; print }' "$B/build.ninja" > "$T/vars"   # this edge's variables only
DEFINES=$(sed -n 's/^  DEFINES = //p' "$T/vars"); FLAGS=$(sed -n 's/^  FLAGS = //p' "$T/vars"); INCLUDES=$(sed -n 's/^  INCLUDES = //p' "$T/vars")
test -n "$FLAGS" || fail "no FLAGS"; test -n "$INCLUDES" || fail "no INCLUDES"
echo "== FLAGS: $FLAGS"
cc1() { # cc1 OUTFLAGS SRC LOG : one gcc, exact target flags (eval: build.ninja quotes the CMAKE_BUILD_TYPE define)
  eval "nice -n 10 gcc $DEFINES $INCLUDES $FLAGS $1 $2" > "$3" 2>&1
}
nwarn() { { grep -c ': warning:' "$1" || true; }; }
# baseline: unpatched sources
cc1 -fsyntax-only executables/nr-ue.c "$T/nr-ue.pre.log" || { cat "$T/nr-ue.pre.log"; fail "baseline nr-ue.c does not compile"; }
cc1 -fsyntax-only executables/nr-uesoftmodem.c "$T/sm.pre.log" || { cat "$T/sm.pre.log"; fail "baseline nr-uesoftmodem.c does not compile"; }
# patch the container's copy of the tree (dry run first, as in build_iq.sh step 5)
patch --dry-run -p1 < /iq/patches/0001-iqsnap-ring.patch
patch -p1 -N --batch < /iq/patches/0001-iqsnap-ring.patch
for f in nr-ue-iqsnap.c iqsnap_ring.c; do
  if cc1 "-c -o $T/$f.o" "executables/$f" "$T/$f.log"; then echo "== compiled $f: $(nwarn "$T/$f.log") warnings"; else cat "$T/$f.log"; fail "$f does not compile (T0.4)"; fi
  if grep -E ': (warning|error):' "$T/$f.log"; then fail "$f: warnings (T0.4 requires zero)"; fi
done
cc1 -fsyntax-only executables/nr-ue.c "$T/nr-ue.post.log" || { cat "$T/nr-ue.post.log"; fail "patched nr-ue.c does not compile"; }
cc1 -fsyntax-only executables/nr-uesoftmodem.c "$T/sm.post.log" || { cat "$T/sm.post.log"; fail "patched nr-uesoftmodem.c does not compile"; }
for p in nr-ue sm; do
  a=$(nwarn "$T/$p.pre.log"); b=$(nwarn "$T/$p.post.log")
  echo "== $p: warnings before $a, after $b"
  test "$a" = "$b" || { cat "$T/$p.post.log"; fail "$p: the patch changed the warning count"; }
done
if grep -h 'iqsnap' "$T"/*.post.log; then fail "iqsnap-related diagnostics in the patched OAI files"; fi
# T0.6 + T0.2 on the image toolchain
rt_selftest && echo "== rt_selftest: PASS (2 clean accepted, 5 bad rejected)"
O="$T/nr-ue-iqsnap.c.o"
if rt_audit "$O" iqsnap_on_slot; then echo "== rt_audit iqsnap_on_slot: PASS"; else fail "RT audit (T0.2)"; fi
grep -Eqx 'memcpy|__memcpy_chk' "$T/rt.iqsnap_on_slot.s.tgt" || fail "iqsnap_on_slot does not call memcpy through a relocation"
echo "== relocated branch targets: $(tr '\n' ' ' < "$T/rt.iqsnap_on_slot.s.tgt")"
echo "== iqsnap_on_slot(+.cold): $(grep -c . "$T/rt.iqsnap_on_slot.s") lines, rdtsc=$(grep -cw rdtsc "$T/rt.iqsnap_on_slot.s" || true), sfence=$(grep -cw sfence "$T/rt.iqsnap_on_slot.s" || true), .cold part: $(grep -c 'iqsnap_on_slot.cold>:' "$T/rt.all" || true)"
nm "$O" > "$T/nm.txt"
grep -q ' T iqsnap_on_slot$' "$T/nm.txt" || fail "iqsnap_on_slot not a global text symbol"
for s in iqsnap_init iqsnap_mark_exit iqsnap_close iqsnap_enabled; do grep -qE " [TBD] $s\$" "$T/nm.txt" || fail "missing symbol $s"; done
grep -Faq 'iqsnap: disabled (iqsnap.enable=0)' "$O" || fail "object lacks the disabled literal"
grep -Faq 'OAIQSNAP-1.0-SRC' "$O" || fail "object lacks the src_tag literal"
echo "== literals present in object: 'iqsnap: disabled (iqsnap.enable=0)', 'OAIQSNAP-1.0-SRC'"
echo "== undefined symbols of nr-ue-iqsnap.c.o: $(awk '$1=="U"{print $2}' "$T/nm.txt" | tr '\n' ' ')"
nm "$T/iqsnap_ring.c.o" | awk '$1=="U"{print $2}' | tr '\n' ' ' | sed 's/^/== undefined symbols of iqsnap_ring.c.o: /'; echo
echo "IMAGE_COMPILE_CHECK OK"
