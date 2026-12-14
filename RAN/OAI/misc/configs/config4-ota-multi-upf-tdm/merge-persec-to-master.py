#!/usr/bin/env python3
"""Merge config4 per-second CSVs into the MASTER_ota.csv 3-row-header layout.

Each input is a flat per-second CSV from capture-persec.sh:
    time_s,SD1_UL,SD1_DL,SD8_UL,SD8_DL,SD3_UL,SD3_DL
Output is the MASTER structure (3 header rows: experiment / slice / direction;
col 0 = time_s), readable with:
    pandas.read_csv(path, header=[0,1,2], index_col=0)

Usage:
    ./merge-persec-to-master.py OUT.csv  exp_name=path_persec.csv  [exp_name=path ...]
    # e.g.
    ./merge-persec-to-master.py MASTER_config4_ota.csv \
        c4_iperf_60_30_10=/tmp/c4_iperf6030_persec.csv \
        c4_app_orig=/tmp/c4_apporig_persec.csv \
        c4_app_swap=ota_config4_app3_swapped_persec.csv
"""
import sys
import pandas as pd

if len(sys.argv) < 3:
    print(__doc__); sys.exit(1)

out = sys.argv[1]
frames = []
for spec in sys.argv[2:]:
    exp, path = spec.split("=", 1)
    df = pd.read_csv(path).set_index("time_s")
    # flat cols "SD1_UL" -> MultiIndex (exp, "SD1", "UL")
    tuples = [(exp, c.split("_")[0], c.split("_")[1]) for c in df.columns]
    df.columns = pd.MultiIndex.from_tuples(tuples)
    frames.append(df)

merged = pd.concat(frames, axis=1)
merged.index.name = "time_s"
merged.to_csv(out)
print(f"wrote {out}: {merged.shape[0]} rows x {merged.shape[1]} series")
print("experiments:", sorted({c[0] for c in merged.columns}))
