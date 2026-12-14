#!/usr/bin/env bash
# run_tests.sh [BINDIR] - build (plain gcc -O2, ONE invocation at a time) and run the standalone iqsnap tests.
#   1. abi_dump -> ../iqsnap_layout.json (T0.3, C side) and check_layout.py against the spec 5.3 table
#   2. test_ring inside a private user+mount namespace with a root-owned tmpfs (T1 subset)
#   3. the seqlock test again with glibc's non-temporal memcpy forced on (T1.10)
#   4. mock_writer smoke: a real ring + snapshot that the Python reader can be tested against
# Binaries go to BINDIR (default: $IQ_BIN, else the session scratch dir), never into the repo.
# CPU: everything runs under nice 10 and taskset ${TEST_CPUS:-30,31} (the seqlock test uses 2 threads for ~1.5 s).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
SRC=$HERE/../src/executables
BIN=${1:-${IQ_BIN:-/tmp/claude-1000/-home-workstation-Documents-RAN-Research-scalability-730m/52e83216-39f8-4d04-97b1-ed79988885e0/scratchpad/iq_ue/bin}}
CPUS=${TEST_CPUS:-30,31}
mkdir -p "$BIN"
CF=(-std=gnu11 -O2 -Wall -Wextra -I"$SRC")
run() { nice -n 10 taskset -c "$CPUS" "$@"; }
echo "== build ($(gcc --version | head -1))"
run gcc "${CF[@]}" "$HERE/abi_dump.c" -o "$BIN/abi_dump"
run gcc "${CF[@]}" -pthread "$HERE/test_ring.c" "$SRC/iqsnap_ring.c" -o "$BIN/test_ring"
run gcc "${CF[@]}" "$HERE/mock_writer.c" "$SRC/iqsnap_ring.c" -o "$BIN/mock_writer"
echo "== T0.3 layout"
"$BIN/abi_dump" > "$BIN/iqsnap_layout.json"
if cmp -s "$BIN/iqsnap_layout.json" "$HERE/../iqsnap_layout.json"; then echo "iqsnap_layout.json unchanged"; else
  cp "$BIN/iqsnap_layout.json" "$HERE/../iqsnap_layout.json"; echo "iqsnap_layout.json UPDATED"; fi
python3 "$HERE/check_layout.py" "$HERE/../iqsnap_layout.json"
W=$(mktemp -d "$BIN/../ns.XXXXXX"); EXT=$(mktemp -d "$BIN/../ext.XXXXXX")
trap 'rmdir "$W" 2>/dev/null || true; rm -rf "$EXT"' EXIT
case "$(stat -f -c %T "$EXT")" in tmpfs) echo "EXT_DIR $EXT is tmpfs; the NOT_TMPFS case needs a disk filesystem" >&2; exit 2;; esac
crash0=$(ls /var/crash 2>/dev/null | wc -l)
echo "== T1 (private user+mount namespace, tmpfs at $W)"
export BIN W EXT CPUS
unshare -rm bash -c '
  set -euo pipefail
  mount -t tmpfs -o size=320m,mode=0755 iqsnap_test "$W"
  install -d -m 0755 "$W/small"
  mount -t tmpfs -o size=1m,mode=0755 iqsnap_small "$W/small"
  ulimit -c 0
  nice -n 10 taskset -c "$CPUS" "$BIN/test_ring" "$W" "$EXT"
  echo "== T1.10: seqlock with GLIBC_TUNABLES=glibc.cpu.x86_non_temporal_threshold=0x4040 (NT memcpy for 92 KB copies)"
  GLIBC_TUNABLES=glibc.cpu.x86_non_temporal_threshold=0x4040 nice -n 10 taskset -c "$CPUS" "$BIN/test_ring" "$W" "$EXT" seqlock_nt
  echo "== mock_writer smoke (real ring, 12 captures, snapshot)"
  install -d -m 0755 "$W/ue"
  nice -n 10 "$BIN/mock_writer" --dir "$W/ue" --captures 12 --leave-odd --snapshot "$BIN/mock_ring_default.bin"
  nice -n 10 "$BIN/mock_writer" --dir "$W/ue" --dur-ms 10 --frame-mod 1 --period-ms 10 --req-gap-ms 10 --shift -3 --captures 5 --exit-state closed --snapshot "$BIN/mock_ring_stress.bin"
'
crash1=$(ls /var/crash 2>/dev/null | wc -l)
echo "== /var/crash entries before $crash0, after $crash1"
test "$crash0" = "$crash1" || { echo "deliberate crashes left a report in /var/crash" >&2; exit 1; }
python3 - "$BIN/mock_ring_default.bin" <<'PY'
import struct, sys
b = open(sys.argv[1], 'rb').read()
magic, = struct.unpack_from('<Q', b, 0); pub, = struct.unpack_from('<Q', b, 0x208)
N, = struct.unpack_from('<I', b, 0x28); stride, = struct.unpack_from('<Q', b, 0x30); cap, = struct.unpack_from('<I', b, 0x40)
ok = lost = 0
for k in range(max(0, pub - N), pub):
    e = 8192 + (k % N) * stride
    seq, idx = struct.unpack_from('<QQ', b, e); nsamps, = struct.unpack_from('<I', b, e + 0x20); t0, = struct.unpack_from('<q', b, e + 0x48)
    if seq != 2 * k + 2:          # overwritten by a newer (here: the deliberately odd) entry -> lost, as in spec 6.2
        lost += 1; continue
    assert idx == k, (k, seq, idx)
    w = struct.unpack_from('<%dI' % nsamps, b, e + 4096)
    assert all(w[i] == ((t0 + i) * 2654435761) & 0xffffffff for i in range(nsamps)), k
    ok += 1
odd, = struct.unpack_from('<Q', b, 8192 + (pub % N) * stride)
assert odd == 2 * pub + 1 and lost == 1 and ok == N - 1, (odd, lost, ok)
print('mock ring snapshot: magic %s, pub_count %d, %d entries verified from Python (seq, pub_index, payload), %d lost to the open entry %d (seq %d, odd)'
      % (b[:8], pub, ok, lost, pub, odd))
PY
echo "ALL STANDALONE TESTS PASSED"
