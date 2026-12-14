#!/usr/bin/env python3
"""Fig. 10: compute placement impact on eMBB-VA latency, frame rate and throughput (Edge, Campus HPC, LCF).

    python3 plot_fig10.py              -> fig10_compute_placement.pdf / .png next to this file (as printed in the paper)
    python3 plot_fig10.py --unrounded  -> the same figure from the unrounded means

Input: fig10_compute_placement.csv (this folder), one row per 120 s pass: 52 UL and 52 DL passes per tier.
  (a) end-to-end latency = RAN RTT p95 (URLLC-RT telemetry round trip) + network p95 (edge -> tier) + GPU inference
      p95, stacked; UL passes. Edge runs the inference at the base station, so its network part is 0.
  (b) frames processed per second at the inference server; UL passes.
  (c) eMBB-VA delivered throughput: UL at the UPF (UL passes), DL received at the UE (DL passes).
All values are means over the passes. As printed in the paper, the RAN RTT is rounded to whole ms, the network and
inference parts and the throughput to 0.1, and the frame rate down to a whole frame (67 / 90 / 89 for 67.8 / 90.0 /
89.7 fps); --unrounded plots the means as they are.
"""
import csv
import math
import os
import statistics as st
import sys

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt                       # noqa: E402

matplotlib.rcParams['pdf.fonttype'] = 42              # embed TrueType fonts (no Type 3)
matplotlib.rcParams['ps.fonttype'] = 42

HERE = os.path.dirname(os.path.abspath(__file__))
AS_PRINTED = '--unrounded' not in sys.argv[1:]
TIERS = ['Edge', 'Campus', 'LCF']
rows = list(csv.DictReader(open(os.path.join(HERE, 'fig10_compute_placement.csv'))))


def mean(tier, direction, col):
    return st.mean(float(r[col]) for r in rows if r['tier'] == tier and r['direction'] == direction and r[col] != '')


V = {t: {'rtt': mean(t, 'UL', 'ran_rtt_p95_ms'), 'net': mean(t, 'UL', 'network_p95_ms'),
         'inf': mean(t, 'UL', 'inference_p95_ms'), 'fps': mean(t, 'UL', 'fps'),
         'ul': mean(t, 'UL', 'embb_va_mbps'), 'dl': mean(t, 'DL', 'embb_va_mbps')} for t in TIERS}
if AS_PRINTED:
    for v in V.values():
        v.update(rtt=round(v['rtt']), net=round(v['net'], 1), inf=round(v['inf'], 1), fps=math.floor(v['fps']),
                 ul=round(v['ul'], 1), dl=round(v['dl'], 1))
fmt = (lambda x: f'{x:g}') if AS_PRINTED else (lambda x: f'{x:.1f}')

BLUE, AMBER, RED, PURPLE, GREEN = '#2a78d6', '#eda100', '#eb6834', '#6250d6', '#1baf7a'
PARTS = [('rtt', 'RAN RTT (p95)', BLUE), ('net', 'Network', AMBER), ('inf', 'GPU inference', RED)]
plt.rcParams.update({'font.family': 'DejaVu Sans', 'font.size': 10})
fig, (a, b, c) = plt.subplots(1, 3, figsize=(6.0, 3.1), sharey=True, gridspec_kw={'width_ratios': [2.26, 1.22, 1.0]})
fig.subplots_adjust(left=0.085, right=0.985, bottom=0.24, top=0.74, wspace=0.27)
y = list(range(len(TIERS)))[::-1]
H = 0.65

left = [0.0] * len(TIERS)
for k, name, color in PARTS:
    w = [V[t][k] for t in TIERS]
    a.barh(y, w, left=left, color=color, height=H, label=name, edgecolor='white', linewidth=0.8)
    left = [l + x for l, x in zip(left, w)]
for yi, tot in zip(y, left):
    a.text(tot + 4, yi, fmt(round(tot, 1)), va='center', fontsize=10)
a.set_xlim(0, 108)
a.set_xticks([0, 20, 40, 60, 80, 100])
a.set_xlabel('Latency (ms)')
a.set_yticks(y)
a.set_yticklabels(TIERS)
a.legend(loc='lower left', bbox_to_anchor=(-0.04, 1.02), ncol=2, frameon=False, fontsize=10, handlelength=1.4,
         columnspacing=1.0, handletextpad=0.5, borderaxespad=0.2)

fps = [V[t]['fps'] for t in TIERS]
b.barh(y, fps, color=PURPLE, height=H)
for yi, f in zip(y, fps):
    b.text(f + 2, yi, fmt(f), va='center', fontsize=10)
b.set_xlim(0, 103)
b.set_xticks([0, 45, 90])
b.set_xlabel('FPS')

h = H / 2
ul, dl = [V[t]['ul'] for t in TIERS], [V[t]['dl'] for t in TIERS]
c.barh([p + h / 2 for p in y], ul, height=h * 0.94, color=BLUE, label='UL')
c.barh([p - h / 2 for p in y], dl, height=h * 0.94, color=GREEN, label='DL')
for yi, u, d in zip(y, ul, dl):
    c.text(u + 0.6, yi + h / 2, fmt(u), va='center', fontsize=10)
    c.text(d + 0.6, yi - h / 2, fmt(d), va='center', fontsize=10)
c.set_xlim(0, 38)
c.set_xticks([0, 15, 30])
c.set_xlabel('Rate (Mbps)')
c.legend(loc='lower right', bbox_to_anchor=(1.12, 1.02), ncol=2, frameon=False, fontsize=10, handlelength=1.4,
         columnspacing=1.0, handletextpad=0.5, borderaxespad=0.2)

for ax, tag in ((a, '(a) End-to-end latency'), (b, '(b) Frame rate'), (c, '(c) Throughput')):
    ax.grid(True, axis='x', color='#d9d9d9', linewidth=0.7)
    ax.set_axisbelow(True)
    for side in ('top', 'right', 'left'):
        ax.spines[side].set_visible(False)
    ax.spines['bottom'].set_color('#444444')
    ax.spines['bottom'].set_linewidth(0.8)
    ax.tick_params(axis='x', colors='#444444', labelsize=10, width=0.8, length=3.5)
    ax.tick_params(axis='y', length=0, labelsize=10)
    ax.xaxis.label.set_size(11)
    ax.text(0.5, -0.36, tag, transform=ax.transAxes, ha='center', va='top', fontsize=11)
for ext in ('png', 'pdf'):
    out = os.path.join(HERE, f'fig10_compute_placement.{ext}')
    fig.savefig(out, dpi=400, bbox_inches='tight', facecolor='white', pad_inches=0.02)
    print('wrote', os.path.relpath(out, HERE))
for t in TIERS:
    v = V[t]
    print(f"{t:7s} latency {fmt(v['rtt'])} + {fmt(v['net'])} + {fmt(v['inf'])} = {fmt(round(v['rtt'] + v['net'] + v['inf'], 1))} ms, "
          f"{fmt(v['fps'])} fps, eMBB-VA UL {fmt(v['ul'])} / DL {fmt(v['dl'])} Mb/s")
