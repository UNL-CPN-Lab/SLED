#!/usr/bin/env python3
"""Regenerate every paper figure and table in experiment-data/ from its CSV.

    python3 regenerate_all.py

Needs Python 3.8+ with matplotlib. Each folder holds one CSV, the script that reads it, and its outputs; every script
reads only its own folder and writes next to itself. Folders not listed below are run too when they hold a
plot_*.py or make_*.py script (one per folder).
"""
import glob
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STEPS = [  # (folder, script, arguments, paper item)
    ('fig6-resource-allocation', 'plot_fig6.py', [], 'Fig. 6'),
    ('fig7-scalability-ocudu-vs-oai', 'plot_fig7.py', [], 'Fig. 7'),
    ('fig7-scalability-ocudu-vs-oai', 'plot_fig7.py', ['--as-printed'], 'Fig. 7, first submitted version'),
    ('fig8-two-slice-ns-oranslice-sl', 'plot_fig8.py', [], 'Fig. 8'),
    ('fig9-latency-ns-vs-sl', 'plot_fig9.py', [], 'Fig. 9'),
    ('fig10-compute-placement', 'plot_fig10.py', [], 'Fig. 10'),
    ('table2-agent-tokens', 'make_table2.py', [], 'Table II'),
    ('table4-hpc-workloads', 'make_table4.py', [], 'Table IV'),
]
listed = {f for f, _, _, _ in STEPS}
for folder in sorted(os.listdir(HERE)):
    if folder not in listed and os.path.isdir(os.path.join(HERE, folder)):
        for s in sorted(glob.glob(os.path.join(HERE, folder, 'plot_*.py')) + glob.glob(os.path.join(HERE, folder, 'make_*.py'))):
            STEPS.append((folder, os.path.basename(s), [], folder))

failed = []
for folder, script, args, item in STEPS:
    path = os.path.join(HERE, folder, script)
    if not os.path.exists(path):
        print(f'== {item}: {folder}/{script} not present, skipped')
        continue
    print(f'== {item}: {folder}/{script} {" ".join(args)}', flush=True)
    r = subprocess.run([sys.executable, path] + args, cwd=os.path.join(HERE, folder))
    if r.returncode:
        failed.append(f'{folder}/{script}')
print('\nall done' if not failed else '\nFAILED: ' + ', '.join(failed))
sys.exit(1 if failed else 0)
