#!/usr/bin/env bash
# run_in_ns.sh CMD... - run CMD in a private user+mount namespace (unshare -rm: uid 0 inside, mapped to the caller)
# with a fresh tmpfs at $IQSNAP_TEST_DIR (root-owned 0755 inside, not /dev/shm), plus $IQSNAP_TEST_DIR/ue (0755).
# This is what iqsnap_ring_create demands of the UE's /iqsnap bind mount, so mock_writer and reader tests can run
# unprivileged. Everything vanishes when CMD exits. Nothing on the host is mounted or written outside MNT.
#   MNT (default: a new dir under $TMPDIR) is only the mount point; SIZE (default 256m) is the tmpfs size.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
MADE=0; if [ -z "${MNT:-}" ]; then MNT=$(mktemp -d "${TMPDIR:-/tmp}/iqns.XXXXXX"); MADE=1; fi
SIZE=${SIZE:-256m}
[ $# -ge 1 ] || { echo "usage: run_in_ns.sh CMD..." >&2; exit 2; }
export IQSNAP_TEST_DIR=$MNT PATH="${IQ_BIN:-$HERE}:$PATH"
rc=0
unshare -rm bash -c '
  set -e
  mount -t tmpfs -o "size='"$SIZE"',mode=0755" iqsnap_test "$IQSNAP_TEST_DIR"
  install -d -m 0755 "$IQSNAP_TEST_DIR/ue"
  exec "$@"' run_in_ns "$@" || rc=$?
if [ "$MADE" = 1 ]; then rmdir "$MNT" 2>/dev/null || true; fi   # the tmpfs vanished with the namespace; drop the mount point
exit "$rc"
