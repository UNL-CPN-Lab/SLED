#!/usr/bin/env bash
# make_patch.sh TREE [OUT]
#   Regenerates patches/0001-iqsnap-ring.patch (-p1, relative to /root/openairinterface5g in the cap8 image) from
#   src/executables/* (the 5 new files) plus the 7 hunks of IQSNAP_SPEC_v1.0 rev 3 sections 4.2-4.4.
#   TREE = a pristine copy of the cap8 tree (preflight.sh extracts one). Every anchor line is asserted by content at
#   the line number the spec cites before anything is inserted; any mismatch aborts.
#   Light: pure bash/python/diff, no compiler. Writes only OUT and a temp dir under $TMPDIR.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
TREE=${1:?usage: make_patch.sh TREE [OUT]}
OUT=${2:-$HERE/patches/0001-iqsnap-ring.patch}
W=$(mktemp -d "${TMPDIR:-/tmp}/iqpatch.XXXXXX")
trap 'rm -rf "$W"' EXIT
mkdir -p "$W/a/executables" "$W/b/executables"
for f in executables/nr-ue.c executables/nr-uesoftmodem.c CMakeLists.txt; do
  cp "$TREE/$f" "$W/a/$f"
  cp "$TREE/$f" "$W/b/$f"
done
for f in iqsnap_abi.h nr-ue-iqsnap.h iqsnap_ring.h iqsnap_ring.c nr-ue-iqsnap.c; do
  cp "$HERE/src/executables/$f" "$W/b/executables/$f"
done
python3 - "$W/b" <<'PY'
import sys
b = sys.argv[1]

def edit(rel, inserts):
    """inserts: list of (line_no, expected_line_text, [new lines]) applied bottom-up after asserting every anchor"""
    p = '%s/%s' % (b, rel)
    lines = open(p).read().split('\n')
    for n, want, _ in inserts:
        got = lines[n - 1]
        if got != want:
            sys.exit('ANCHOR MISMATCH %s:%d\n  want: %r\n  got:  %r' % (rel, n, want, got))
    for n, _, new in sorted(inserts, key=lambda t: -t[0]):
        lines[n:n] = new
    open(p, 'w').write('\n'.join(lines))

# 4.2 nr-ue.c: include after :44; hook after :1067 (tx_wait_for_dlsch[slot] = 0;), before the closing brace at :1068
edit('executables/nr-ue.c', [
    (44, '#include "log.h"', ['#include "executables/nr-ue-iqsnap.h"']),
    (1067, '    tx_wait_for_dlsch[slot] = 0;', [
        '    if (__builtin_expect(iqsnap_enabled, 0)) { // iqsnap: memcpy + atomics only, after RX/TX dispatch',
        '      const iqsnap_slot_in_t iq = {.abs_slot = absolute_slot, .rx_timestamp = rx_timestamp, .now = &current_time,',
        '                                   .rxp = rxp, .hfn = curMsg.proc.hfn_rx, .frame = curMsg.proc.frame_rx,',
        '                                   .slot = curMsg.proc.nr_slot_rx, .rx_slot_type = curMsg.proc.rx_slot_type,',
        '                                   .first_sym_samp = firstSymSamp, .read_block_size = readBlockSize,',
        '                                   .iq_shift = iq_shift_to_apply, .first_after_sync = !wait_for_prev_slot};',
        '      iqsnap_on_slot(UE, &iq);',
        '    }']),
])
# context asserts that are not insertion points (F1 / D-2 / D-3)
src = open('%s/executables/nr-ue.c' % b).read().split('\n')
# after the include insert (+1 line), :1055/:1058/:1066/:1068 are shifted by one
for n, want in [(1055, '    int slot = curMsgTx->proc.nr_slot_tx;'),
                (1058, '    int wait_for_prev_slot = stream_status == STREAM_STATUS_SYNCED ? 1 : 0;'),
                (1066, '    stream_status = STREAM_STATUS_SYNCED;')]:
    if src[n] != want:
        sys.exit('ANCHOR MISMATCH nr-ue.c:%d want %r got %r' % (n, want, src[n]))
if src[1067 + 1 + 8] != '  }':
    sys.exit('ANCHOR MISMATCH nr-ue.c:1068 closing brace not after the hook: %r' % src[1067 + 1 + 8])

# 4.3 nr-uesoftmodem.c: 4 hunks
edit('executables/nr-uesoftmodem.c', [
    (83, '#include "executables/nr-ue-ru.h"', ['#include "executables/nr-ue-iqsnap.h"']),
    (139, '  oai_exit = 1;', ['  iqsnap_mark_exit(assert);   // one release store; no-op if iqsnap never initialised or is disabled']),
    (437, '  nrue_init_openair0();', ['  iqsnap_init(PHY_vars_UE_g[0][0]);   // consumes --iqsnap.*; never aborts; before mlockall and threads']),
    (494, '  }', ['  iqsnap_close();                     // UE_thread joined at :486: abort-publish an open entry, state CLOSED']),
])
s = open('%s/executables/nr-uesoftmodem.c' % b).read().split('\n')
# post-insert sanity: exit_function context, lock_memory_to_ram after init, nrue_ru_end after close
chk = [(135 + 1, 'void exit_function(const char *file, const char *function, const int line, const char *s, const int assert)'),
       (439 + 3, '  lock_memory_to_ram();'),
       (486 + 3, '        int ret = pthread_join(phy_vars->main_thread, NULL);'),
       (496 + 4, '  nrue_ru_end();')]
for n, want in chk:
    if s[n - 1] != want:
        sys.exit('ANCHOR MISMATCH nr-uesoftmodem.c (post-insert line %d) want %r got %r' % (n, want, s[n - 1]))

# 4.4 CMakeLists.txt: anchored after :1929 (nr-ue-ru.c), before phy_scope_interface.c at :1930
edit('CMakeLists.txt', [
    (1929, '  ${OPENAIR_DIR}/executables/nr-ue-ru.c', ['  ${OPENAIR_DIR}/executables/nr-ue-iqsnap.c',
                                                   '  ${OPENAIR_DIR}/executables/iqsnap_ring.c']),
])
c = open('%s/CMakeLists.txt' % b).read().split('\n')
if c[1923 - 1] != 'add_executable(nr-uesoftmodem' or c[1932 - 1] != '  ${OPENAIR1_DIR}/PHY/TOOLS/phy_scope_interface.c':
    sys.exit('ANCHOR MISMATCH CMakeLists.txt add_executable(nr-uesoftmodem) block')
print('hunks applied: nr-ue.c x2, nr-uesoftmodem.c x4, CMakeLists.txt x1')
PY
{
  cat <<'HDR'
iqsnap v1.0 (IQSNAP_SPEC_v1.0.md revision 3): IQ snapshot ring in nr-uesoftmodem.

Base:   /root/openairinterface5g inside oai-nr-ue-slicing:v2.1-tdm-cap8 (RootFS layer-list sha256 9563dd3e...)
Apply:  cd /root/openairinterface5g && patch --dry-run -p1 < 0001-iqsnap-ring.patch && patch -p1 -N --batch < 0001-iqsnap-ring.patch
Adds:   executables/{iqsnap_abi.h, nr-ue-iqsnap.h, iqsnap_ring.h, iqsnap_ring.c, nr-ue-iqsnap.c}
Edits:  executables/nr-ue.c (2 hunks), executables/nr-uesoftmodem.c (4 hunks), CMakeLists.txt (1 hunk). Nothing else.
Source: app_layer/apps/iq_streaming/ue_image/src/executables/ ; regenerate with make_patch.sh (do not edit this file by hand).

HDR
  # diff exits 1 when files differ; any other status is an error
  (cd "$W" && { diff -ruN a b || test $? -eq 1; }) | sed -E 's/^((\+\+\+|---) [^\t]+)\t.*$/\1/'
} > "$W/out.patch"
mv "$W/out.patch" "$OUT"
echo "wrote $OUT ($(wc -l < "$OUT") lines, md5 $(md5sum < "$OUT" | cut -c1-32))"
