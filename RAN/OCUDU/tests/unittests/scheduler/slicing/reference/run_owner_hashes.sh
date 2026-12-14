#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI
#
# Regenerates the owner-sequence hashes that slice_tdm_test.cpp compares the production slot-owner function with.
# The hashes come from the reference implementation itself: its functions are cut out of the reference source tree
# VERBATIM (nothing of it is stored in this repository), compiled with owner_hashes_main.c and run.
#
#   OAI_TREE=<openairinterface5g source tree with the slicing functions> ./run_owner_hashes.sh          # print the table
#   OAI_TREE=<...> ./run_owner_hashes.sh --check                                                         # compare with the test
#
# Optional: OAI_PATCH_0004=<path of 0004-ns-tdm.patch>, the single-slice patch that holds the DL copy of the function
# (default: $OAI_TREE/../../../app_layer/ns_ss/gnb_image/0004-ns-tdm.patch, the layout of the oai-slicing repository).
# Needs a C compiler (gcc). The printed lines have the format of the table in slice_tdm_test.cpp.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
: "${OAI_TREE:?set OAI_TREE to the reference source tree (e.g. .../oai-slicing/ran/as-built/openairinterface5g)}"
PATCH=${OAI_PATCH_0004:-$OAI_TREE/../../../app_layer/ns_ss/gnb_image/0004-ns-tdm.patch}
COMMON=$OAI_TREE/openair2/LAYER2/NR_MAC_COMMON
for f in "$COMMON/nr_mac_common.c" "$COMMON/nr_mac_common_tdd.c" "$OAI_TREE/common/utils/nr/nr_common.c" "$PATCH"; do
    [ -f "$f" ] || { echo "missing reference file: $f" >&2; exit 2; }
done
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT

sed -n '/^static int ul_slice_gcd/,/^}/p' "$COMMON/nr_mac_common.c" > "$W/verbatim_gcd.inc"
sed -n '/^int nr_ul_slice_index_for_slot/,/^}/p' "$COMMON/nr_mac_common.c" > "$W/verbatim_ul.inc"
sed -n '/^bool is_ul_slot/,/^}/p;/^bool is_dl_slot/,/^}/p;/^bool is_mixed_slot/,/^}/p' "$COMMON/nr_mac_common_tdd.c" > "$W/verbatim_tdd.inc"
sed -n '/^int get_slot_idx_in_period/,/^}/p' "$OAI_TREE/common/utils/nr/nr_common.c" > "$W/verbatim_idx.inc"
sed -n 's/^+//p' "$PATCH" | sed -n '/^static int ns_gcd/,/^}/p;/^static int ns_dl_index_for_slot/,/^}/p' > "$W/verbatim_ns_dl.inc"
for f in "$W"/verbatim_*.inc; do
    [ -s "$f" ] || { echo "could not extract $(basename "$f") from the reference sources" >&2; exit 2; }
done

cp "$HERE/owner_hashes_main.c" "$W/"
(cd "$W" && ${CC:-gcc} -O1 -Wall -o owner_hashes owner_hashes_main.c)
"$W/owner_hashes" | awk '{printf "    {\"%s %s %s\", %s},\n", $1, $2, $3, $4}' > "$W/table.txt"

if [ "${1:-}" = "--check" ]; then
    grep -E '^    \{"[A-Za-z0-9_]+ (UL|DL) w[0-9]+", 0x[0-9a-f]+ULL\},$' "$HERE/../slice_tdm_test.cpp" > "$W/test_table.txt"
    if diff -q "$W/table.txt" "$W/test_table.txt" > /dev/null; then
        echo "OK: the $(wc -l < "$W/table.txt") hashes of slice_tdm_test.cpp are those of the reference functions"
    else
        echo "MISMATCH between the reference hashes (<) and slice_tdm_test.cpp (>):" >&2
        diff "$W/table.txt" "$W/test_table.txt" >&2 || true
        exit 1
    fi
else
    cat "$W/table.txt"
fi
