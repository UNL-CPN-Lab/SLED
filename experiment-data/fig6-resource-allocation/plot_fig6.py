#!/usr/bin/env python3
"""Fig. 6: per-slice OTA uplink (left) and downlink (right) throughput under five slice policies, with 95 % CIs.

    python3 plot_fig6.py          -> fig6_resource_allocation.pdf / .png next to this file

Input: fig6_resource_allocation.csv (this folder), one row per 120 s pass (50 UL + 50 DL passes per policy) and the two
uplink capacity runs. Markers = mean over the passes; bars = 95 % confidence interval of the mean (Student t, n = 50).
Dashed "Target":
  UL: the slice's share of the uplink symbols x the measured uplink capacity. The first slice also owns the 3-symbol
      special slot, so e.g. 60/30/10 gives 52.7/35.5/11.8 % of the symbols. Capacity = mean of the two capacity runs
      (all three slices saturated), 49.7 Mb/s.
  DL: ratio x 61.3 Mb/s, the downlink capacity used in the paper. The downlink is work-conserving, so a slice may
      exceed its target.
"""
import csv
import os
import statistics as st

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt                       # noqa: E402
from matplotlib.lines import Line2D                   # noqa: E402

matplotlib.rcParams['pdf.fonttype'] = 42              # embed TrueType fonts (no Type 3)
matplotlib.rcParams['ps.fonttype'] = 42

HERE = os.path.dirname(os.path.abspath(__file__))
POLICIES = ['80-10-10', '60-30-10', '45-45-10', '30-60-10', '10-80-10']
X_LABELS = [p.replace('-', '/') for p in POLICIES]
COLUMN = {'eMBB-VA': 'embb_va_mbps', 'eMBB-BT': 'embb_bt_mbps', 'URLLC-RT': 'urllc_rt_mbps'}
UL_SYMBOL_SHARE = {'eMBB-VA': [76.4, 52.7, 44.1, 26.4, 2.7], 'eMBB-BT': [11.8, 35.5, 44.1, 61.8, 85.5]}  # % of UL symbols
RATIO = {'eMBB-VA': [80, 60, 45, 30, 10], 'eMBB-BT': [10, 30, 45, 60, 80]}
CAP_DL = 61.3
T95 = {50: 2.0096}                                    # Student t (0.975, n-1 dof)

SERIES = {'eMBB-VA': {'color': '#233d4d', 'marker': 'o'},
          'eMBB-BT': {'color': '#fe7f2d', 'marker': 's'},
          'URLLC-RT': {'color': '#06d6a0', 'marker': '^'}}

rows = list(csv.DictReader(open(os.path.join(HERE, 'fig6_resource_allocation.csv'))))
cap = [sum(float(r[c]) for c in COLUMN.values()) for r in rows if r['row_type'] == 'ul_capacity']
CAP_UL = st.mean(cap)


def stats(policy, direction, col):
    v = [float(r[col]) for r in rows if r['row_type'] == 'pass' and r['policy'] == policy
         and r['direction'] == direction and r[col] != '']
    return round(st.mean(v), 4), round(st.stdev(v), 4), len(v)   # 4 decimals, as the paper's pipeline stored them


plt.rcParams.update({'font.family': 'DejaVu Sans', 'font.size': 19})
fig, axes = plt.subplots(1, 2, figsize=(12.8, 5.2))
x = list(range(len(POLICIES)))
for ax, d, ylabel in ((axes[0], 'UL', 'UL (Mbps)'), (axes[1], 'DL', 'DL (Mbps)')):
    for name, sty in SERIES.items():
        s = [stats(p, d, COLUMN[name]) for p in POLICIES]
        mean = [m for m, _, _ in s]
        ci = [T95.get(n, 2.0) * sd / n ** 0.5 for _, sd, n in s]
        ax.plot(x, mean, color=sty['color'], marker=sty['marker'], markersize=7, linewidth=2, markeredgewidth=0,
                label=name, clip_on=False, zorder=3)
        if max(ci) > 0.05:                            # URLLC-RT's spread is <= 0.01 Mbps
            ax.errorbar(x, mean, yerr=ci, fmt='none', ecolor='#111111', elinewidth=1.6, capsize=7, capthick=1.6,
                        zorder=4, clip_on=False)
    for name in ('eMBB-VA', 'eMBB-BT'):
        target = ([s / 100 * CAP_UL for s in UL_SYMBOL_SHARE[name]] if d == 'UL'
                  else [r / 100 * CAP_DL for r in RATIO[name]])
        ax.plot(x, target, color=SERIES[name]['color'], linestyle='--', linewidth=2.2, alpha=0.85, zorder=1,
                clip_on=False)
    ax.annotate('0.4 Mbps', xy=(2, 0.4), xytext=(2, 3.9), ha='center', fontsize=15, color=SERIES['URLLC-RT']['color'])
    ax.set_ylabel(ylabel, fontsize=22)
    ax.set_xticks(x)
    ax.set_xticklabels(X_LABELS, rotation=45, ha='right', fontsize=19)
    ax.set_ylim(-3, 65)
    ax.set_yticks([0, 20, 40, 60])
    ax.grid(True, color='#d9d9d9', linewidth=0.9, zorder=0)
    ax.set_axisbelow(True)
    for spine in ax.spines.values():
        spine.set_linewidth(1.2)
        spine.set_color('#444444')

handles, labels = axes[0].get_legend_handles_labels()
handles.append(Line2D([], [], color='#555555', linestyle='--', linewidth=2.2))
labels.append('Target')
fig.legend(handles, labels, loc='upper center', ncol=len(labels), frameon=False, fontsize=19,
           bbox_to_anchor=(0.5, 1.06), handlelength=2.4, columnspacing=1.8)
fig.tight_layout(rect=[0, 0.02, 1, 0.94])
fig.canvas.draw()                                     # shared x label 6 pt under the lowest tick label
low = min(ax.xaxis.get_tightbbox(fig.canvas.get_renderer()).y0 for ax in axes) - 6 * fig.dpi / 72
fig.supxlabel('Slice Ratios (eMBB-VA/eMBB-BT/URLLC-RT)', fontsize=22,
              y=fig.transFigure.inverted().transform((0, low))[1], va='top')
for ext in ('png', 'pdf'):
    out = os.path.join(HERE, f'fig6_resource_allocation.{ext}')
    fig.savefig(out, dpi=300, bbox_inches='tight', facecolor='white')
    print('wrote', os.path.relpath(out, HERE))
print(f'UL capacity {CAP_UL:.2f} Mb/s (mean of the two capacity runs), DL capacity {CAP_DL} Mb/s')
